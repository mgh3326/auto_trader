"""Upbit order-finished booking: runner, monitor wiring and kernel switch (hk 11171).

The kernel is a fake and the sleep is injected, so nothing waits for real.
"""

import asyncio
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.upbit_fill_booking as booking
from app.core.config import Settings, settings

REPO_ROOT = Path(__file__).resolve().parents[2]
LOGGER = booking.logger.name
ORDER = "order-a"


def _result(**row: Any) -> dict[str, Any]:
    return {"success": True, "reconciled": [{"order_id": ORDER, **row}]}


NO_ROW: dict[str, Any] = {"success": True, "reconciled": []}
BOOKED = _result(verdict="filled", action="booked")


class FakeKernel:
    """Returns the scripted results in order; an exception instance is raised."""

    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class BlockedKernel:
    """Holds every call until ``release``; records concurrency and cancellation."""

    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.result = result
        self.entered: list[str] = []
        self.cancelled: list[str] = []
        self.active = 0
        self.max_active = 0
        self.release = asyncio.Event()

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        order_id = kwargs["order_id"]
        self.entered.append(order_id)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.append(order_id)
            raise
        finally:
            self.active -= 1
        if self.result is not None:
            return self.result
        return {
            "success": True,
            "reconciled": [
                {"order_id": order_id, "verdict": "filled", "action": "booked"}
            ],
        }


class Sleeper:
    """Records each delay. A delay listed in ``blocked`` never returns."""

    def __init__(self, *blocked: float) -> None:
        self.delays: list[float] = []
        self.blocked = blocked

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if delay in self.blocked:
            await asyncio.Event().wait()


async def _spin() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _drain(runner: booking.UpbitFillBookingRunner) -> None:
    await asyncio.wait_for(asyncio.gather(*runner._tasks.values()), timeout=1)


def _lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER and r.levelno == level
    ]


@pytest.fixture
def caplog_info(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


async def _run(
    *results: Any,
) -> tuple[FakeKernel, Sleeper]:
    kernel, sleeper = FakeKernel(*results), Sleeper()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=sleeper)
    runner.submit(ORDER)
    await _drain(runner)
    return kernel, sleeper


# ------------------------------------------------------------- result table


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        {"action": "marked_cancelled", "verdict": "cancelled"},
        {"action": "noop_terminal", "verdict": "filled"},
        {"action": "booked", "verdict": "filled"},
        {"action": "noop_already_booked", "verdict": "filled"},
    ],
)
async def test_finished_row_ends_after_one_attempt(
    row: dict[str, Any], caplog_info: pytest.LogCaptureFixture
) -> None:
    kernel, sleeper = await _run(_result(**row))

    assert sleeper.delays == [5.0]
    assert kernel.calls == [
        {
            "market": "crypto",
            "broker": "upbit",
            "order_id": ORDER,
            "dry_run": False,
            "rung_sweep": False,
        }
    ]
    assert _lines(caplog_info, logging.WARNING) == []
    (info,) = _lines(caplog_info, logging.INFO)
    assert f"order_id={ORDER} action={row['action']}" in info


@pytest.mark.asyncio
async def test_row_gone_after_it_was_seen_is_finished(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    kernel, sleeper = await _run(_result(verdict="partial", action="booked"), NO_ROW)

    assert sleeper.delays == [5.0, 15.0]
    assert len(kernel.calls) == 2
    assert _lines(caplog_info, logging.WARNING) == []
    (info,) = _lines(caplog_info, logging.INFO)
    assert "action=row_closed" in info


@pytest.mark.asyncio
async def test_row_never_seen_tries_three_times_then_logs_info(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    kernel, sleeper = await _run(NO_ROW, NO_ROW, NO_ROW)

    assert sleeper.delays == [5.0, 15.0, 60.0]
    assert len(kernel.calls) == 3
    assert _lines(caplog_info, logging.WARNING) == []
    (info,) = _lines(caplog_info, logging.INFO)
    assert "action=no_open_row" in info


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,named",
    [
        (_result(verdict="pending", action="noop_pending"), "action=noop_pending"),
        (
            _result(
                verdict="filled",
                action="noop_fill_facts_unproven",
                reason_code="fill_facts_missing",
            ),
            "reason_code=fill_facts_missing",
        ),
        (
            _result(verdict="filled", action="skipped_row_locked"),
            "action=skipped_row_locked",
        ),
        (
            _result(verdict="deferred", action="deferred_transient_retryable"),
            "action=deferred_transient_retryable",
        ),
        (
            _result(verdict="cancelled", action="noop_evidence_boundary"),
            "action=noop_evidence_boundary",
        ),
        (_result(verdict="partial", action="booked"), "verdict=partial"),
        (_result(verdict="anomaly", error="secret detail"), "verdict=anomaly"),
        (
            _result(verdict="filled", action="booked", error="secret detail"),
            "action=booked",
        ),
        ({"success": False, "error": "secret detail"}, "action=None"),
        (RuntimeError("secret detail"), "error=RuntimeError"),
    ],
)
async def test_unfinished_result_tries_three_times_then_warns_once(
    result: Any, named: str, caplog_info: pytest.LogCaptureFixture
) -> None:
    kernel, sleeper = await _run(result, result, result)

    assert sleeper.delays == [5.0, 15.0, 60.0]
    assert len(kernel.calls) == 3
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert f"order_id={ORDER}" in warning
    assert named in warning
    assert "secret detail" not in warning
    assert _lines(caplog_info, logging.INFO) == []


@pytest.mark.asyncio
async def test_retry_stops_at_the_first_finished_result(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    _, sleeper = await _run(RuntimeError("boom"), BOOKED)

    assert sleeper.delays == [5.0, 15.0]
    assert _lines(caplog_info, logging.WARNING) == []


@pytest.mark.asyncio
async def test_booked_partial_cancel_keeps_its_review_warning(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    _, sleeper = await _run(
        _result(
            verdict="partial",
            action="booked",
            requires_manual_review=True,
            reason_code="unmatched_sell_quantity",
        ),
        NO_ROW,
    )

    assert sleeper.delays == [5.0, 15.0]
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert "reason_code=unmatched_sell_quantity" in warning
    assert _lines(caplog_info, logging.INFO) == []


@pytest.mark.asyncio
async def test_finished_row_needing_review_warns_once(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    _, sleeper = await _run(
        _result(
            verdict="filled",
            action="booked",
            requires_manual_review=True,
            reason_code="unmatched_sell_quantity",
        )
    )

    assert sleeper.delays == [5.0]
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert "reason_code=unmatched_sell_quantity" in warning
    assert _lines(caplog_info, logging.INFO) == []


# -------------------------------------------------------- tasks and the lock


@pytest.mark.asyncio
async def test_second_event_for_an_active_order_is_dropped() -> None:
    kernel = BlockedKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper())

    runner.submit(ORDER)
    runner.submit(ORDER)
    await _spin()
    runner.submit(ORDER)

    assert len(runner._tasks) == 1
    kernel.release.set()
    await _drain(runner)
    assert kernel.entered == [ORDER]
    await _spin()
    assert runner._tasks == {}


@pytest.mark.asyncio
async def test_kernel_calls_of_different_orders_never_overlap() -> None:
    kernel = BlockedKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper())

    runner.submit("order-a")
    runner.submit("order-b")
    await _spin()
    assert kernel.entered == ["order-a"]

    kernel.release.set()
    await _drain(runner)
    assert kernel.entered == ["order-a", "order-b"]
    assert kernel.max_active == 1


@pytest.mark.asyncio
async def test_one_order_wait_does_not_delay_another_attempt() -> None:
    kernel = FakeKernel(
        _result(verdict="pending", action="noop_pending"),
        {"success": True, "reconciled": []},
    )
    sleeper = Sleeper(15.0)
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=sleeper)

    runner.submit(ORDER)
    await _spin()  # order-a is now waiting 15 seconds
    runner.submit("order-b")
    await _spin()

    assert [call["order_id"] for call in kernel.calls] == [ORDER, "order-b"]
    await asyncio.wait_for(runner.close(), timeout=1)


# ----------------------------------------------------------------- shutdown


@pytest.mark.asyncio
async def test_close_ends_a_waiting_task_at_once(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    kernel = FakeKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper(5.0))
    runner.submit(ORDER)
    await _spin()

    await asyncio.wait_for(runner.close(), timeout=1)

    assert kernel.calls == []
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert warning.endswith(f"order_ids={ORDER}")

    runner.submit("order-late")
    await _spin()
    assert kernel.calls == []
    assert "order-late" not in runner._tasks


@pytest.mark.asyncio
async def test_close_lets_a_running_call_finish(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    kernel = BlockedKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper())
    runner.submit(ORDER)
    await _spin()

    closing = asyncio.create_task(runner.close())
    await _spin()
    assert not closing.done()
    kernel.release.set()
    await asyncio.wait_for(closing, timeout=1)

    assert kernel.cancelled == []
    assert _lines(caplog_info, logging.WARNING) == []


@pytest.mark.asyncio
async def test_close_does_not_wait_for_a_next_attempt_after_a_running_call(
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    kernel = BlockedKernel(_result(verdict="pending", action="noop_pending"))
    sleeper = Sleeper()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=sleeper)
    runner.submit(ORDER)
    await _spin()

    closing = asyncio.create_task(runner.close())
    await _spin()
    kernel.release.set()
    await asyncio.wait_for(closing, timeout=1)

    assert sleeper.delays == [5.0]
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert warning.endswith(f"order_ids={ORDER}")


@pytest.mark.asyncio
async def test_close_cancels_a_call_that_outlasts_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog_info: pytest.LogCaptureFixture
) -> None:
    assert booking.CLOSE_TIMEOUT_SECONDS == 20.0
    monkeypatch.setattr(booking, "CLOSE_TIMEOUT_SECONDS", 0.01)
    kernel = BlockedKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper())
    runner.submit("order-a")
    runner.submit("order-b")  # queued behind the lock
    await _spin()

    await asyncio.wait_for(runner.close(), timeout=1)

    assert kernel.entered == ["order-a"]
    assert kernel.cancelled == ["order-a"]
    (warning,) = _lines(caplog_info, logging.WARNING)
    assert warning.endswith("order_ids=order-a,order-b")


# ----------------------------------------------------------- monitor wiring


@pytest.fixture
def monitor_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WS_MONITOR_HEARTBEAT_PATH", str(tmp_path / "heartbeat.json"))


def _monitor(
    monkeypatch: pytest.MonkeyPatch, *, enabled: bool, mode: str = "upbit"
) -> Any:
    from websocket_monitor import UnifiedWebSocketMonitor

    monkeypatch.setattr(settings, "UPBIT_LIVE_AUTO_RECONCILE_ENABLED", enabled)
    monitor = UnifiedWebSocketMonitor(mode=mode)
    monitor._record_execution_ledger_fill = AsyncMock(return_value="inserted")
    monitor._has_committed_upbit_execution_fill = AsyncMock(return_value=True)
    monitor._project_upbit_proposal_fill = AsyncMock(return_value=True)
    monitor._send_fill_notification = AsyncMock()
    return monitor


def _event(state: str, uuid: str | None = ORDER) -> dict[str, Any]:
    event = {
        "code": "KRW-BTC",
        "ask_bid": "BID",
        "price": "92800000",
        "trade_price": 92_800_000,
        "trade_volume": "0.0003",
        "executed_volume": "0.0003",
        "trade_timestamp": 1_752_409_596_000,
        "state": state,
    }
    if uuid is not None:
        event["uuid"] = uuid
    return event


def test_switch_default_is_off() -> None:
    assert Settings.model_fields["UPBIT_LIVE_AUTO_RECONCILE_ENABLED"].default is False


def test_switched_off_monitor_does_not_import_the_kernel(monitor_env: None) -> None:
    code = (
        "import sys, websocket_monitor as m\n"
        "m.settings.UPBIT_LIVE_AUTO_RECONCILE_ENABLED = False\n"
        "assert m.UnifiedWebSocketMonitor(mode='upbit')._fill_booking is None\n"
        "assert 'app.services.upbit_fill_booking' not in sys.modules\n"
        "assert 'app.mcp_server.tooling.live_order_ledger' not in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.asyncio
async def test_switched_off_events_keep_calls_counters_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    monitor_env: None,
    caplog_info: pytest.LogCaptureFixture,
) -> None:
    monitor = _monitor(monkeypatch, enabled=False)
    assert monitor._fill_booking is None
    caplog_info.clear()

    for state in ("trade", "done", "cancel"):
        await monitor._on_upbit_order(_event(state))

    assert monitor.upbit_messages_received == 3
    assert monitor.upbit_execution_events_received == 2
    monitor._record_execution_ledger_fill.assert_awaited_once()
    monitor._has_committed_upbit_execution_fill.assert_awaited_once()
    assert monitor._project_upbit_proposal_fill.await_count == 2
    monitor._send_fill_notification.assert_awaited_once()
    messages = [
        r.getMessage() for r in caplog_info.records if r.name == "websocket_monitor"
    ]
    assert messages == [
        "Upbit fill processed: KRW-BTC bid 0.0003@92800000.0",
        f"Upbit terminal fill evidence processed: order_id={ORDER}",
        "Upbit non-trade state ignored: cancel",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["upbit", "both"])
async def test_switched_on_done_and_cancel_call_the_kernel(
    monkeypatch: pytest.MonkeyPatch, monitor_env: None, mode: str
) -> None:
    kernel = AsyncMock(return_value=BOOKED)
    monkeypatch.setattr(booking, "live_reconcile_orders_impl", kernel)
    monitor = _monitor(monkeypatch, enabled=True, mode=mode)
    monitor._fill_booking._sleep = Sleeper()

    for state in ("done", "cancel"):
        kernel.reset_mock()
        await monitor._on_upbit_order(_event(state))
        await _drain(monitor._fill_booking)
        kernel.assert_awaited_once_with(
            market="crypto",
            broker="upbit",
            order_id=ORDER,
            dry_run=False,
            rung_sweep=False,
        )
    assert monitor.upbit_execution_events_received == 1  # cancel is not counted


@pytest.mark.asyncio
async def test_switched_on_other_events_submit_nothing(
    monkeypatch: pytest.MonkeyPatch, monitor_env: None
) -> None:
    monitor = _monitor(monkeypatch, enabled=True)
    kernel = FakeKernel()
    runner = booking.UpbitFillBookingRunner(kernel=kernel, sleep=Sleeper())
    monitor._fill_booking = runner

    await monitor._on_upbit_order(_event("trade"))
    await monitor._on_upbit_order(_event("wait"))
    await monitor._on_upbit_order(_event("done", uuid=None))
    await monitor._on_upbit_order(_event("cancel", uuid=" "))

    assert runner._tasks == {}
    await _spin()
    assert kernel.calls == []


def test_kis_mode_never_builds_the_runner(
    monkeypatch: pytest.MonkeyPatch, monitor_env: None
) -> None:
    assert _monitor(monkeypatch, enabled=True, mode="kis")._fill_booking is None


@pytest.mark.asyncio
async def test_receive_path_is_free_while_the_kernel_is_blocked(
    monkeypatch: pytest.MonkeyPatch, monitor_env: None
) -> None:
    kernel = BlockedKernel()
    monitor = _monitor(monkeypatch, enabled=True)
    monitor._fill_booking = booking.UpbitFillBookingRunner(
        kernel=kernel, sleep=Sleeper()
    )

    await asyncio.wait_for(monitor._on_upbit_order(_event("done")), timeout=1)
    await _spin()
    assert kernel.active == 1

    await asyncio.wait_for(
        monitor._on_upbit_order(_event("trade", uuid="order-b")), timeout=1
    )
    monitor._record_execution_ledger_fill.assert_awaited_once()
    assert kernel.active == 1

    kernel.release.set()
    await _drain(monitor._fill_booking)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "committed",
    [{"return_value": False}, {"side_effect": RuntimeError("db down")}],
)
async def test_done_submits_after_early_return_or_error(
    monkeypatch: pytest.MonkeyPatch,
    monitor_env: None,
    committed: dict[str, Any],
) -> None:
    monitor = _monitor(monkeypatch, enabled=True)
    monitor._has_committed_upbit_execution_fill = AsyncMock(**committed)
    monitor._fill_booking = MagicMock()

    await monitor._on_upbit_order(_event("done"))

    monitor._project_upbit_proposal_fill.assert_not_awaited()
    monitor._fill_booking.submit.assert_called_once_with(ORDER)


@pytest.mark.asyncio
async def test_stop_closes_the_runner_after_the_sink_flush(
    monkeypatch: pytest.MonkeyPatch, monitor_env: None
) -> None:
    monitor = _monitor(monkeypatch, enabled=True)
    order: list[str] = []
    monitor._ledger_sink.flush = AsyncMock(side_effect=lambda: order.append("flush"))
    monitor._fill_booking = MagicMock()
    monitor._fill_booking.close = AsyncMock(side_effect=lambda: order.append("close"))

    await monitor.stop()

    assert order == ["flush", "close"]


# ------------------------------------------------------------- kernel switch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs,sweeps,report",
    [
        ({}, 1, {"ran": True}),
        ({"rung_sweep": True}, 1, {"ran": True}),
        ({"rung_sweep": False}, 0, {"ran": False}),
    ],
)
async def test_kernel_rung_sweep_switch(
    kwargs: dict[str, bool], sweeps: int, report: dict[str, bool]
) -> None:
    from app.mcp_server.tooling import live_order_ledger as live

    with (
        patch.object(
            live,
            "run_resting_rung_sweep",
            new=AsyncMock(return_value={"ran": True}),
        ) as sweep,
        patch.object(
            live, "_count_open_live_ledger_rows", new=AsyncMock(return_value=0)
        ),
        patch.object(
            live, "_count_beyond_reach_live_ledger_rows", new=AsyncMock(return_value=0)
        ),
        patch.object(
            live, "_list_open_live_ledger_rows", new=AsyncMock(return_value=[])
        ),
    ):
        result = await live.live_reconcile_orders_impl(
            market="crypto", broker="upbit", order_id=ORDER, dry_run=False, **kwargs
        )

    assert result["success"] is True
    assert sweep.await_count == sweeps
    assert result["proposal_rung_sweep"] == report

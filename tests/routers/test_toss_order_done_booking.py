"""hk 11172 — Toss finished events, with no broker or external database."""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import JSON, MetaData, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.review import TossLiveOrderLedger

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("order_id", ["A", None])
async def test_order_scope_and_sweep(monkeypatch, order_id):
    from app.mcp_server.tooling import toss_live_ledger as ledger

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        execution_options={"schema_translate_map": {"review": None}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Keep the real ORM queries. Only the SQLite DDL needs a portable JSON type.
    table = TossLiveOrderLedger.__table__.to_metadata(MetaData())
    for column in table.columns:
        if isinstance(column.type, JSONB):
            column.type = JSON()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(table.create)
        async with sessions() as db:
            for index, key in enumerate(("B", "A"), 1):
                db.add(
                    TossLiveOrderLedger(
                        id=index,
                        trade_date=datetime.now(UTC),
                        operation_kind="place",
                        market="kr",
                        symbol="005930",
                        side="buy",
                        order_type="limit",
                        client_order_id=key,
                        broker_order_id=key,
                        status="anomaly",
                        requires_manual_review=True,
                        last_reconcile_error={"status_code": 503},
                    )
                )
            await db.commit()

        repair = AsyncMock(return_value={})
        sweep = AsyncMock(return_value={"ran": True})
        one = AsyncMock(return_value={"action": "booked", "verdict": "filled"})
        monkeypatch.setattr(ledger, "_order_session_factory", lambda: sessions)
        monkeypatch.setattr(
            ledger, "_repair_terminal_toss_proposal_projections", repair
        )
        monkeypatch.setattr(ledger, "run_resting_rung_sweep", sweep)
        monkeypatch.setattr(ledger, "_reconcile_one_toss_row", one)
        monkeypatch.setattr(
            ledger.TossReadClient,
            "from_settings",
            lambda: SimpleNamespace(aclose=AsyncMock()),
        )
        monkeypatch.setattr(
            ledger.TossBatchEvidenceSource, "build", AsyncMock(return_value=None)
        )
        if order_id:
            result = await ledger.toss_reconcile_orders_impl(
                order_id=order_id, dry_run=False, rung_sweep=False, limit=1
            )
            sweep.assert_not_awaited()
        else:
            result = await ledger.toss_reconcile_orders_impl(dry_run=False)
            sweep.assert_awaited_once_with(dry_run=False)
        assert result["proposal_rung_sweep"] == {"ran": order_id is None}
        assert repair.await_args.kwargs["order_id"] == order_id
        assert all(
            call.kwargs["project_proposal_rungs"] for call in one.await_args_list
        )
        expected = ["A"] if order_id else ["B", "A"]
        assert [
            call.args[0].broker_order_id for call in one.await_args_list
        ] == expected
        assert result["reopened"]["reopened"] == len(expected)
        async with sessions() as db:
            rows = await db.scalars(
                select(TossLiveOrderLedger).order_by(TossLiveOrderLedger.id)
            )
            assert [row.status for row in rows] == [
                "anomaly" if order_id else "accepted",
                "accepted",
            ]
    finally:
        await engine.dispose()


PATH = "/trading/api/execution-ledger/toss/orders/done"
BODY = {"order_id": "A", "event": "FILL"}
TOKEN_HEADER = "X-Execution-Ledger-Ingest-Token"
HEADER = {TOKEN_HEADER: "test-only"}


@pytest.fixture
def app(monkeypatch):
    from fastapi import FastAPI

    from app.core.config import settings
    from app.middleware.auth import AuthMiddleware
    from app.routers.execution_ledger_ingest import router

    monkeypatch.setattr(settings, "EXECUTION_LEDGER_INGEST_TOKEN", "test-only")
    monkeypatch.setattr(settings, "TOSS_ORDER_DONE_BOOKING_ENABLED", True)
    application = FastAPI()
    application.include_router(router)
    application.add_middleware(AuthMiddleware)
    return application


async def _post(app, body=BODY, headers=HEADER):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        return await client.post(PATH, json=body, headers=headers)


async def test_disabled_and_token_gate(app, monkeypatch):
    import builtins

    from app.core.config import Settings, settings
    from app.middleware.auth import AuthMiddleware

    session = AsyncMock(side_effect=AssertionError("session auth reached"))
    monkeypatch.setattr(AuthMiddleware, "_load_user", session)
    assert Settings.model_fields["TOSS_ORDER_DONE_BOOKING_ENABLED"].default is False
    original = builtins.__import__
    imports = []

    def track(name, *args, **kwargs):
        if name.endswith("toss_live_ledger"):
            imports.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", track)
    for enabled in (True, False):
        monkeypatch.setattr(settings, "TOSS_ORDER_DONE_BOOKING_ENABLED", enabled)
        for headers in (
            {},
            {"Cookie": "session=sample"},
            {TOKEN_HEADER: "wrong"},
        ):
            assert (await _post(app, headers=headers)).status_code == 401
    assert (await _post(app)).status_code == 404
    monkeypatch.setattr(settings, "EXECUTION_LEDGER_INGEST_TOKEN", "")
    assert (await _post(app)).status_code == 403
    assert not hasattr(app.state, "toss_fill_booking")
    session.assert_not_awaited()
    assert imports == []


@pytest.mark.parametrize(
    "bad",
    [
        {"order_id": ""},
        {"order_id": "A" * 129},
        {"order_id": "A B"},
        {"order_id": "A\n"},
        {"order_id": "A\x00B"},
        {"order_id": 1},
        {"event": "PARTIAL_FILL"},
        {"event": "REPLACED"},
        {"qty": 3},
        {"price": 5},
    ],
)
async def test_closed_body(app, bad):
    assert (await _post(app, {**BODY, **bad})).status_code == 422
    assert not hasattr(app.state, "toss_fill_booking")


def _runner(monkeypatch, kernel):
    from app.mcp_server.tooling import toss_live_ledger
    from app.routers import execution_ledger_ingest

    monkeypatch.setattr(toss_live_ledger, "toss_reconcile_orders_impl", kernel)
    runner = execution_ledger_ingest._create_toss_runner()
    runner._sleep = AsyncMock()
    return runner


async def test_nonblocking_duplicate_and_capacity(app, monkeypatch):

    from app.routers import execution_ledger_ingest

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        await release.wait()
        return {
            "success": True,
            "reconciled": [{"order_id": "A", "action": "marked_cancelled"}],
        }

    kernel = AsyncMock(side_effect=blocked)
    runner = _runner(monkeypatch, kernel)
    monkeypatch.setattr(execution_ledger_ingest, "_create_toss_runner", lambda: runner)
    try:
        response = await asyncio.wait_for(_post(app), 2)
        assert response.status_code == 202
        assert response.json() == {"status": "accepted"}
        await asyncio.wait_for(entered.wait(), 1)
        assert app.state.toss_fill_booking is runner
        for i in range(99):
            assert runner.submit(str(i)) == "accepted"
        duplicate = await _post(app, {**BODY, "event": "CANCELED"})
        assert duplicate.status_code == 202
        assert duplicate.json() == {"status": "already_running"}
        full = await _post(app, {**BODY, "order_id": "B"})
        assert full.status_code == 503
        assert full.json() == {"detail": "booking_capacity"}
        kernel.assert_awaited_once_with(order_id="A", dry_run=False, rung_sweep=False)
    finally:
        release.set()
        await runner.close()
    closed = await _post(app)
    assert closed.status_code == 503
    assert closed.json() == {"detail": "booking_capacity"}
    assert kernel.await_count == 1


@pytest.mark.parametrize(
    ("rows", "calls"),
    [
        ([{"action": "marked_expired"}], 1),
        ([{"action": "noop_terminal"}], 1),
        ([{"action": "audit_only_cancel_row"}], 1),
        ([{"action": "booked", "verdict": "filled"}], 1),
        ([{"action": "noop_already_booked", "verdict": "filled"}], 1),
        ([{"action": "marked_cancelled", "error": "failed"}], 3),
        ([{"action": "booked", "verdict": "partial"}], 3),
        ([{"action": "noop_already_booked", "verdict": "partial"}], 3),
        ([{"action": "noop_pending"}], 3),
        ([{"action": "skipped_row_locked"}], 3),
        ([{"action": "deferred_transient_retryable"}], 3),
        ([{"action": "noop_order_id_mismatch"}], 3),
        ([{"action": "noop_evidence_boundary"}], 3),
        ([{"action": "noop_stale_evidence"}], 3),
        ([{"action": "noop_terminal"}, {"action": "noop_pending"}], 3),
        ([], 3),
    ],
)
async def test_toss_attempts(monkeypatch, rows, calls, caplog):

    caplog.set_level(logging.INFO)
    kernel = AsyncMock(
        return_value={
            "success": True,
            "reconciled": [{"order_id": "A", **row} for row in rows],
        }
    )
    runner = _runner(monkeypatch, kernel)
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    assert kernel.await_count == calls
    assert [call.args[0] for call in runner._sleep.await_args_list] == [5, 15, 60][
        :calls
    ]
    logs = [
        record
        for record in caplog.records
        if "Toss fill booking" in record.getMessage()
    ]
    assert len(logs) == 1
    assert logs[0].levelno == (logging.WARNING if rows and calls == 3 else logging.INFO)


async def test_disappeared_order(monkeypatch):

    kernel = AsyncMock(
        side_effect=[
            {
                "success": True,
                "reconciled": [{"order_id": "A", "action": "noop_pending"}],
            },
            {"success": True, "reconciled": []},
        ]
    )
    runner = _runner(monkeypatch, kernel)
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    assert kernel.await_count == 2


@pytest.mark.parametrize("submitted", [False, True])
async def test_lifespan_closes_before_cleanup(monkeypatch, submitted):

    from app import main
    from app.routers import execution_ledger_ingest

    monkeypatch.setattr(main.broker, "is_worker_process", True)
    monkeypatch.setattr(main, "setup_monitoring", AsyncMock())
    calls = Mock()
    monkeypatch.setattr(
        main, "cleanup_monitoring", AsyncMock(side_effect=calls.cleanup)
    )
    runner = SimpleNamespace(
        submit=Mock(return_value="accepted"), close=AsyncMock(side_effect=calls.close)
    )
    create = Mock(return_value=runner)
    monkeypatch.setattr(execution_ledger_ingest, "_create_toss_runner", create)
    monkeypatch.setattr(main.settings, "TOSS_ORDER_DONE_BOOKING_ENABLED", True)
    monkeypatch.setattr(main.settings, "EXECUTION_LEDGER_INGEST_TOKEN", "test-only")
    api = main.create_app()
    async with api.router.lifespan_context(api):
        if submitted:
            assert (await _post(api, {**BODY, "event": "CANCELED"})).status_code == 202
    assert create.call_count == int(submitted)
    assert runner.close.await_count == int(submitted)
    assert [call[0] for call in calls.mock_calls] == (
        ["close", "cleanup"] if submitted else ["cleanup"]
    )


@pytest.fixture
def sellable_cache(monkeypatch):
    from app.services import toss_sellable_cache

    cache = AsyncMock()
    getter = Mock(return_value=cache)
    monkeypatch.setattr(toss_sellable_cache, "get_shared_sellable_cache", getter)
    return getter


async def test_each_booking_invalidates_distinct_symbols(monkeypatch, sellable_cache):
    from unittest.mock import call

    partial = {
        "order_id": "A",
        "action": "booked",
        "verdict": "partial",
        "symbol": "BBB",
    }
    final = {**partial, "verdict": "filled"}
    calls = Mock()
    calls.attach_mock(sellable_cache.return_value.invalidate_many, "invalidate")
    kernel = AsyncMock(
        side_effect=[
            {"success": True, "reconciled": [partial]},
            {
                "success": True,
                "reconciled": [
                    final,
                    final,
                    {**final, "symbol": "AAA"},
                    {**final, "symbol": "CCC", "action": "noop_already_booked"},
                ],
            },
        ]
    )
    calls.attach_mock(kernel, "reconcile")
    runner = _runner(monkeypatch, kernel)
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    attempt = call.reconcile(order_id="A", dry_run=False, rung_sweep=False)
    assert calls.mock_calls == [
        attempt,
        call.invalidate(["BBB"]),
        attempt,
        call.invalidate(["AAA", "BBB"]),
    ]


async def test_cache_error_preserves_booking(monkeypatch, sellable_cache, caplog):
    caplog.set_level(logging.INFO)
    sellable_cache.return_value.invalidate_many.side_effect = RuntimeError("cache down")
    kernel = AsyncMock(
        return_value={
            "success": True,
            "reconciled": [
                {
                    "order_id": "A",
                    "action": "booked",
                    "verdict": "filled",
                    "symbol": "AAA",
                }
            ],
        }
    )
    runner = _runner(monkeypatch, kernel)
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    assert kernel.await_count == 1
    assert "sellable-cache invalidation failed" in caplog.text
    assert "cache down" in caplog.text
    assert "Toss fill booking finished: order_id=A action=booked" in caplog.text
    assert "needs a check" not in caplog.text


@pytest.mark.parametrize(
    ("action", "review", "warning"),
    [
        ("booked", True, True),
        ("booked", False, False),
        ("requires_manual_review", True, True),
        ("requires_manual_review", False, True),
        ("noop_evidence_boundary", True, False),
        ("noop_fill_facts_unproven", True, False),
        ("noop_pending", True, False),
    ],
)
async def test_missing_row_verdict(
    monkeypatch, sellable_cache, caplog, action, review, warning
):
    caplog.set_level(logging.INFO)
    row = {
        "order_id": "A",
        "action": action,
        "symbol": "AAA",
        "verdict": "partial",
        "requires_manual_review": review,
    }
    kernel = AsyncMock(
        side_effect=[
            {"success": True, "reconciled": [row]},
            {"success": True, "reconciled": []},
        ]
    )
    runner = _runner(monkeypatch, kernel)
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    assert kernel.await_count == 2
    if action != "booked":
        sellable_cache.assert_not_called()
    (log,) = [r for r in caplog.records if "Toss fill booking" in r.message]
    if warning:
        assert log.levelno == logging.WARNING
        assert f"action={action}" in log.message
    else:
        assert log.levelno == logging.INFO
        assert "action=row_closed" in log.message


async def test_upbit_booking_ignores_toss_cache(sellable_cache):
    from app.services.upbit_fill_booking import UpbitFillBookingRunner

    kernel = AsyncMock(
        return_value={
            "success": True,
            "reconciled": [
                {
                    "order_id": "A",
                    "action": "booked",
                    "verdict": "filled",
                    "symbol": "KRW-BTC",
                }
            ],
        }
    )
    runner = UpbitFillBookingRunner(kernel=kernel, sleep=AsyncMock())
    runner.submit("A")
    await asyncio.gather(*runner._tasks.values())
    assert kernel.await_count == 1
    sellable_cache.assert_not_called()

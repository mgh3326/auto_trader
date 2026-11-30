"""Kill-ledger state transitions and fail-open alerts (hk 7441)."""

from __future__ import annotations

import json

import pytest

from app.services.pilot_safety import alerts
from app.services.pilot_safety.kill_store import (
    _append_operator_resume,
    global_kill_state,
    persist_kill,
)


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    """Minimal async session: newest-event read + insert capture."""

    def __init__(self, newest=None):
        self.newest = newest
        self.inserts: list[dict] = []
        self.commits = 0

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "pg_advisory_xact_lock" in sql:
            return _FakeResult(None)
        if "ORDER BY seq DESC" in sql:
            return _FakeResult(self.newest)
        self.inserts.append(dict(params or {}))
        return _FakeResult(None)

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_empty_ledger_is_not_killed():
    state = await global_kill_state(_FakeSession())
    assert state == {"killed": False, "since": None}


@pytest.mark.asyncio
async def test_newest_resume_lifts_kill():
    state = await global_kill_state(_FakeSession(newest=("operator_resume", None)))
    assert state["killed"] is False


@pytest.mark.asyncio
async def test_persist_kill_is_idempotent():
    session = _FakeSession(newest=("global_kill", None))
    assert await persist_kill(session, pilot="p2", details={}) is False
    assert session.inserts == []
    session2 = _FakeSession()
    assert await persist_kill(session2, pilot="p2", details={"a": 1}) is True
    assert session2.inserts[0]["pilot"] == "p2"
    assert json.loads(session2.inserts[0]["details"]) == {"a": 1}
    assert session2.commits == 1


@pytest.mark.asyncio
async def test_resume_appends_operator_event():
    session = _FakeSession()
    await _append_operator_resume(
        session, actor="operator:robin", reason="losses reviewed"
    )
    details = json.loads(session.inserts[0]["details"])
    assert details == {"actor": "operator:robin", "reason": "losses reviewed"}
    assert session.commits == 1


def test_alert_is_noop_without_webhook(monkeypatch):
    monkeypatch.setattr(alerts, "_configured_webhook", lambda: None)
    assert alerts.alert("kill", "x", event_key="k1", fields={"pilot": "p2"}) is False


def test_alert_dedupes_same_event_key(monkeypatch):
    monkeypatch.setattr(
        alerts, "_configured_webhook", lambda: "https://example.test/wh"
    )
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda *a, **k: sent.append(a) or _noop())
    _sent_backup = set(alerts._sent)
    try:
        assert alerts.alert("fill", "x", event_key="e1") is True
        assert alerts.alert("fill", "x", event_key="e1") is False
    finally:
        alerts._sent.clear()
        alerts._sent.update(_sent_backup)


async def _noop():
    return None


@pytest.mark.asyncio
async def test_p4_reader_never_loads_unscoped_order_rows():
    from app.services.pilot_safety.journal_pnl import p4_ledger

    class HistoricalAccounts:
        async def execute(self, statement, params=None):
            assert "SELECT event_key" not in str(statement)
            return _FakeResult((1,))

    ledger = await p4_ledger(HistoricalAccounts())
    assert ledger.realized is None
    assert ledger.unknown_reasons == ("p4_account_unconfigured",)


@pytest.mark.asyncio
async def test_kill_append_can_leave_commit_to_lock_owner():
    session = _FakeSession()
    assert await persist_kill(session, pilot="p6", details={}, commit=False)
    assert len(session.inserts) == 1
    assert session.commits == 0


@pytest.mark.asyncio
async def test_entry_fence_locks_before_reading_kill_state():
    from app.services.pilot_safety.kill_store import entry_blocked_at_fence

    class Session(_FakeSession):
        async def execute(self, statement, params=None):
            trace.append(str(statement))
            return await super().execute(statement, params)

    trace = []
    assert await entry_blocked_at_fence(Session(("global_kill", None)))
    assert "pg_advisory_xact_lock" in trace[0]
    assert "ORDER BY seq DESC" in trace[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actor", ["system:clock", "auto_trader-design", "operator:auto_trader-design"]
)
async def test_resume_rejects_non_operator_actor(actor):
    session = _FakeSession()
    with pytest.raises(ValueError, match="operator actor"):
        await _append_operator_resume(session, actor=actor, reason="review")
    assert not session.inserts


def test_resume_writer_is_only_referenced_by_operator_cli():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    allowed = {
        "scripts/pilot_global_kill.py",
        "app/services/pilot_safety/kill_store.py",
    }
    for folder in ("app", "scripts"):
        for path in (root / folder).rglob("*.py"):
            if path.relative_to(root).as_posix() not in allowed:
                source = path.read_text(encoding="utf-8")
                assert "_append_operator_resume" not in source, path
                assert "scripts.pilot_global_kill" not in source, path


@pytest.mark.asyncio
async def test_failed_kill_read_rolls_back_only_its_savepoint():
    from contextlib import asynccontextmanager

    from app.services.pilot_safety.kill_store import read_global_kill_state

    class Session:
        failed = False

        @asynccontextmanager
        async def begin_nested(self):
            try:
                yield
            except ValueError:
                self.failed = False
                raise

        async def execute(self, statement):
            self.failed = True
            raise ValueError("missing kill relation")

    session = Session()
    with pytest.raises(ValueError, match="missing kill relation"):
        await read_global_kill_state(session)
    assert not session.failed


@pytest.mark.asyncio
async def test_cli_drains_queued_alert_after_order_work(monkeypatch):
    monkeypatch.setattr(
        alerts, "_configured_webhook", lambda: "https://example.test/wh"
    )
    calls = []

    async def send(*args):
        calls.append("sent")

    async def command():
        assert alerts.alert("fill", "x", event_key="cli-drain-test")
        assert not calls
        return "result"

    monkeypatch.setattr(alerts, "_send", send)
    assert await alerts.finish_alerts(command()) == "result"
    assert calls == ["sent"]


@pytest.mark.asyncio
async def test_entry_fence_refuses_stale_journal_proof(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncConnection

    from app.services.pilot_safety import kill_store

    session = MagicMock(spec=AsyncConnection)
    monkeypatch.setattr(kill_store, "_lock", AsyncMock())
    monkeypatch.setattr(
        kill_store, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    monkeypatch.setattr(
        kill_store, "journal_watermark", AsyncMock(return_value=(1, 2, 3, 5))
    )
    kill_store.set_entry_proof((1, 2, 3, 4))
    assert await kill_store.entry_blocked_at_fence(session)


@pytest.mark.asyncio
async def test_daymarket_mark_uses_daytime_book_and_rejects_missing_clock(monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.brokers.kis import overseas_daytime
    from app.services.kis_us_daymarket_pilot import session
    from app.services.pilot_safety import marks

    async def window(now):
        from datetime import timedelta

        return SimpleNamespace(
            opens=now - timedelta(minutes=1), closes=now + timedelta(minutes=1)
        )

    ask = AsyncMock(
        return_value=SimpleNamespace(
            bid=Decimal(1),
            ask=Decimal(2),
            bid_size=1,
            ask_size=1,
            korean_date=None,
            korean_time=None,
        )
    )
    monkeypatch.setattr(session, "current_window", window)
    monkeypatch.setattr(
        overseas_daytime,
        "OverseasDaytimeClient",
        lambda client: SimpleNamespace(asking_price=ask),
    )
    assert await marks.kis_us_mark("NVDA", "NASD", object()) is None
    ask.assert_awaited_once_with(symbol="NVDA", exchange_code="NASD")


@pytest.mark.asyncio
async def test_closed_kis_mark_uses_verified_latest_session_close(monkeypatch):
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from app.services.daily_loss_monitor import marks as daily_marks
    from app.services.kis_us_daymarket_pilot import session
    from app.services.pilot_safety import marks

    monkeypatch.setattr(session, "current_window", AsyncMock(return_value=None))
    monkeypatch.setattr(daily_marks, "trading_windows", lambda *args: [])
    close = AsyncMock(return_value=Decimal("65"))
    monkeypatch.setattr(marks, "_official_close", close, raising=False)
    assert await marks.kis_kr_mark("005930", None, session=object()) == Decimal("65")
    assert await marks.kis_us_mark("NVDA", "NASD", None, session=object()) == Decimal(
        "65"
    )
    assert [call.args[1:3] for call in close.await_args_list] == [
        ("equity_kr", "005930"),
        ("equity_us", "NVDA"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason, latches",
    [("p4_income_refresh_pending", False), ("p4_income_coverage_unknown", True)],
)
async def test_p4_income_grace_blocks_entries_without_latching(
    monkeypatch, reason, latches
):
    from unittest.mock import AsyncMock

    from app.services.pilot_safety import check
    from app.services.pilot_safety.journal_pnl import PilotLedger

    monkeypatch.setattr(
        check, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    monkeypatch.setattr(
        check,
        "read_ledgers",
        AsyncMock(
            return_value=(PilotLedger("p4", None, "USD", unknown_reasons=(reason,)),)
        ),
    )
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(check, "persist_kill", persist)
    result = await check.check_global_kill(object(), pilot="p2", marks={}, usd_krw=None)
    assert result.blocked
    assert bool(persist.await_count) is latches

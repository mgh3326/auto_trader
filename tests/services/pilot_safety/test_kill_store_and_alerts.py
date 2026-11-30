"""Kill-ledger state transitions and fail-open alerts (hk 7441)."""

from __future__ import annotations

import json

import pytest

from app.services.pilot_safety import alerts
from app.services.pilot_safety.kill_store import (
    global_kill_state,
    persist_kill,
    resume,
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
    await resume(session, operator="robin", reason="losses reviewed")
    details = json.loads(session.inserts[0]["details"])
    assert details == {"operator": "robin", "reason": "losses reviewed"}
    assert session.commits == 1


def test_alert_is_noop_without_webhook(monkeypatch):
    monkeypatch.setattr(alerts.settings, "discord_webhook_alerts", None)
    assert (
        alerts.alert("kill", "x", event_key="k1", fields={"pilot": "p2"}) is False
    )


def test_alert_dedupes_same_event_key(monkeypatch):
    monkeypatch.setattr(
        alerts.settings, "discord_webhook_alerts", "https://example.test/wh"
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

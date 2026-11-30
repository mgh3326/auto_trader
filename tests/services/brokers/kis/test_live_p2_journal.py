import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import (
    DAILY_ORDER_LIMIT,
    PilotJournal,
    PilotJournalBlocked,
)

NOW = datetime(2026, 12, 1, 8, 1, tzinfo=KST)
ACK = {"order_no": "0000000001", "branch_no": "99999"}
BUY = {
    "account_ref": "a" * 64,
    "side": "buy",
    "symbol": "005930",
    "session": "nxt_pre",
    "price": 200_000,
}
SELL = BUY | {
    "side": "sell",
    "entry_signal_id": "entry",
    "entry_price": 199_550,
    "price": 100_000,
}

pytestmark = pytest.mark.asyncio


class FakeDatabase:
    """Exercise the writer against shared rows with a transaction-scoped lock."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.rows = []

    @asynccontextmanager
    async def session(self):
        yield FakeSession(self)


class FakeResult(list):
    def first(self):
        return self[0] if self else None

    def all(self):
        return self


class FakeSession:
    def __init__(self, server):
        self.server = server
        self.transaction_state = None

    @asynccontextmanager
    async def begin(self):
        self.transaction_state = "began"
        try:
            yield
        finally:
            if self.transaction_state == "locked":
                self.server.lock.release()
            self.transaction_state = None

    async def execute(self, sql, params=None):
        sql = str(sql)
        if sql.startswith("SET TRANSACTION"):
            assert self.transaction_state == "began"
            self.transaction_state = "read_committed"
            return
        if "7441001" in sql:
            return None
        if "pg_advisory_xact_lock" in sql:
            assert self.transaction_state == "read_committed"
            assert params == {"key": "review.kis_live_p2_nxt_events"}
            await self.server.lock.acquire()
            self.transaction_state = "locked"
            return

        assert self.transaction_state == "locked"
        await asyncio.sleep(0)
        if sql.startswith("SELECT"):
            if "FROM review.kis_live_p2_nxt_events" in sql:
                return FakeResult(self.server.rows)
            return FakeResult()
        assert sql.startswith("INSERT INTO review.kis_live_p2_nxt_events")
        self.server.rows.append(
            (
                params["signal_id"],
                params["kind"],
                params["at"],
                json.loads(params["payload"]),
            )
        )


@pytest.fixture
def db():
    return FakeDatabase()


@pytest.fixture
def journal(db):
    return PilotJournal(session_factory=db.session)


async def test_claim_is_durable_across_handles_and_blocks_on_unresolved(journal, db):
    await journal.claim("claim-1", NOW, BUY)
    await journal.append("claim-1", "unresolved", NOW, {"reason": "lost_ack"})

    restarted = PilotJournal(session_factory=db.session)
    state = await restarted.snapshot(NOW + timedelta(days=1))
    assert state.pending == state.unresolved == ("claim-1",)
    assert state.orders_today == 0
    with pytest.raises(PilotJournalBlocked, match="pending or unresolved"):
        await restarted.claim("claim-2", NOW + timedelta(days=1), BUY)
    with pytest.raises(PilotJournalBlocked, match="already claimed"):
        await restarted.claim("claim-1", NOW + timedelta(days=1), BUY)


async def test_concurrent_claims_have_one_winner(db, journal):
    async def try_claim(signal_id):
        try:
            await PilotJournal(session_factory=db.session).claim(signal_id, NOW, BUY)
        except PilotJournalBlocked:
            return False
        return True

    outcomes = await asyncio.gather(*(try_claim(str(index)) for index in range(4)))
    assert outcomes.count(True) == 1
    assert (await journal.snapshot(NOW)).orders_today == 1


async def test_claim_accepts_new_price_cap_and_rejects_prices_above_it(journal):
    above_cap_journal = PilotJournal(session_factory=FakeDatabase().session)
    with pytest.raises(ValueError, match="locked price range"):
        await above_cap_journal.claim("above-cap", NOW, BUY | {"price": 1_500_001})

    await journal.claim("at-cap", NOW, BUY | {"price": 1_500_000})

    state = await journal.snapshot(NOW)
    assert [event.signal_id for event in state.events if event.kind == "claim"] == [
        "at-cap"
    ]


async def test_cancel_claim_requires_confirmed_order_and_stays_single_send_after_kill(
    journal,
):
    await journal.claim("claim-1", NOW, BUY)
    with pytest.raises(PilotJournalBlocked, match="confirmed order"):
        await journal.append("claim-1", "cancel_claim", NOW, {})
    await journal.append("claim-1", "ack", NOW, ACK)
    with pytest.raises(PilotJournalBlocked, match="identity changed"):
        await journal.append("claim-1", "ack", NOW, ACK | {"order_no": "0000000002"})
    await journal.kill(NOW)
    await journal.append("claim-1", "cancel_claim", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="previous attempt"):
        await journal.append("claim-1", "cancel_claim", NOW, {})
    await journal.append("claim-1", "cancelled", NOW, {})

    assert (await journal.snapshot(NOW)).pending == ()
    with pytest.raises(PilotJournalBlocked, match="killed"):
        await journal.claim("claim-2", NOW, BUY)


async def _fill_entry(journal, price=199_550):
    await journal.claim("entry", NOW, BUY)
    await journal.append("entry", "ack", NOW, ACK)
    await journal.append("entry", "filled", NOW, {"side": "buy", "fill_price": price})


async def test_daily_count_reserves_an_exit_slot_then_resets_next_day(journal):
    for index in range(DAILY_ORDER_LIMIT - 2):
        await journal.claim(str(index), NOW, BUY)
        await journal.append(str(index), "rejected", NOW, {})
    await _fill_entry(journal)
    await journal.claim("first-exit", NOW, SELL)
    await journal.append("first-exit", "rejected", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="daily order limit"):
        await journal.claim("next-exit", NOW, SELL)
    tomorrow = NOW + timedelta(days=1)
    await journal.claim("next-exit", tomorrow, SELL)
    assert (await journal.snapshot(tomorrow)).orders_today == 1


async def test_ninth_rejected_entry_prevents_next_entry_using_last_slot(journal):
    for index in range(DAILY_ORDER_LIMIT - 1):
        await journal.claim(str(index), NOW, BUY)
        await journal.append(str(index), "rejected", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="requires an exit slot"):
        await journal.claim("next", NOW, BUY)


async def test_sell_must_match_the_one_open_fill(journal):
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("exit", NOW, SELL)
    await _fill_entry(journal)
    with pytest.raises(PilotJournalBlocked, match="already has an open position"):
        await journal.claim("different-entry", NOW, BUY)
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("exit", NOW, SELL | {"symbol": "000660"})
    await journal.claim("exit", NOW, SELL)
    await journal.append("exit", "ack", NOW, ACK)
    await journal.append("exit", "filled", NOW, {"side": "sell", "fill_price": 200_000})
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("another-exit", NOW, SELL)
    await journal.claim("different-entry", NOW, BUY)


async def test_fee_evidence_can_raise_daily_loss_and_is_appended(journal):
    await _fill_entry(journal)
    await journal.claim("sell", NOW, SELL)
    await journal.append("sell", "ack", NOW, ACK)
    await journal.append(
        "sell",
        "filled",
        NOW,
        {"side": "sell", "fill_price": 100_000, "gross_realized_pnl": "-99550"},
    )
    state = await journal.snapshot(NOW)
    reserved = state.events[-1].payload
    assert reserved["cost_basis"] == "reserved_upper_bound"
    assert reserved["loss_gate_cost"] == "315"
    assert not state.daily_loss_limit_reached

    await journal.append(
        "sell", "cost_update", NOW, {"broker_fee": "100", "broker_tax": "220"}
    )
    state = await journal.snapshot(NOW)
    assert state.events[-2].payload == reserved
    assert state.events[-1].payload["cost_basis"] == "broker_reported"
    assert state.events[-1].payload["reserved_cost"] == "315"
    assert state.events[-1].payload["loss_gate_cost"] == "320"
    assert state.daily_loss_limit_reached
    with pytest.raises(PilotJournalBlocked, match="daily loss limit"):
        await journal.claim("next", NOW, BUY)


async def test_second_host_cannot_admit_a_different_kis_account(db, journal):
    await journal.claim("first", NOW, BUY)
    await journal.append("first", "rejected", NOW, {"reason": "proven_no_order"})
    with pytest.raises(PilotJournalBlocked, match="account binding differs"):
        await PilotJournal(session_factory=db.session).claim(
            "second", NOW, BUY | {"account_ref": "b" * 64}
        )

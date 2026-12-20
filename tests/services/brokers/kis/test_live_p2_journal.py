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
    "quantity": 5,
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


class FakeMappingResult(FakeResult):
    def mappings(self):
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
            if "FROM review.binance_spot_pilot_events" in sql:
                return FakeMappingResult()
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

    await journal.claim("at-cap", NOW, BUY | {"price": 1_500_000, "quantity": 1})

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
    await journal.append(
        "entry", "filled", NOW, {"side": "buy", "fill_price": price, "quantity": 5}
    )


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
    await journal.append(
        "exit", "filled", NOW, {"side": "sell", "fill_price": 200_000, "quantity": 5}
    )
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("another-exit", NOW, SELL)
    await journal.claim("different-entry", NOW, BUY)


async def test_fee_evidence_can_raise_daily_loss_and_is_appended(journal):
    await _fill_entry(journal)
    await journal.claim("sell", NOW, SELL | {"price": 165_000})
    await journal.append("sell", "ack", NOW, ACK)
    await journal.append(
        "sell",
        "filled",
        NOW,
        {"side": "sell", "fill_price": 165_000, "quantity": 5},
    )
    state = await journal.snapshot(NOW)
    reserved = state.events[-1].payload
    # gross = (165,000 - 199,550) x 5 = -172,750; reserved sell cost scales with
    # the 5 shares: ceil(165,000 x 5 x 0.00215) + 5 ticks of 100 = 2,274.
    assert reserved["gross_realized_pnl"] == "-172750"
    assert reserved["cost_basis"] == "reserved_upper_bound"
    assert reserved["loss_gate_cost"] == "2274"
    assert not state.daily_loss_limit_reached

    await journal.append(
        "sell", "cost_update", NOW, {"broker_fee": "9000", "broker_tax": "18000"}
    )
    state = await journal.snapshot(NOW)
    assert state.events[-2].payload == reserved
    assert state.events[-1].payload["cost_basis"] == "broker_reported"
    assert state.events[-1].payload["reserved_cost"] == "2274"
    assert state.events[-1].payload["loss_gate_cost"] == "27000"
    # 172,750 + buy reserve 650 + 27,000 reported = 200,400 >= 200,000.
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


async def test_locked_p2_daily_limits_are_the_stage_one_values():
    from app.services.kis_live_p2_costs import DAILY_LOSS_LIMIT_KRW

    assert DAILY_ORDER_LIMIT == 20
    assert DAILY_LOSS_LIMIT_KRW == 200_000


async def test_buy_quantity_must_follow_the_locked_notional_rule(journal):
    # 1,158,000 KRW share -> 1 share (within the 1,500,000 per-share cap).
    await journal.claim("hynix", NOW, BUY | {"price": 1_158_000, "quantity": 1})
    state = await journal.snapshot(NOW)
    assert state.orders_today == 1
    await journal.append("hynix", "rejected", NOW, {})
    with pytest.raises(ValueError, match="locked notional rule"):
        await journal.claim("too-many", NOW, BUY | {"price": 1_158_000, "quantity": 2})
    with pytest.raises(ValueError, match="locked notional rule"):
        await journal.claim("too-few", NOW, BUY | {"price": 50_000, "quantity": 19})
    # 50,000 KRW share -> 20 shares (1,000,000 KRW).
    await journal.claim("cheap", NOW, BUY | {"price": 50_000, "quantity": 20})


async def test_exit_must_sell_exactly_the_entry_quantity(journal):
    await _fill_entry(journal)
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("short-exit", NOW, SELL | {"quantity": 4})
    with pytest.raises(PilotJournalBlocked, match="match the open"):
        await journal.claim("long-exit", NOW, SELL | {"quantity": 6})
    await journal.claim("exit", NOW, SELL)
    await journal.append("exit", "ack", NOW, ACK)
    with pytest.raises(ValueError, match="differs from its claim"):
        await journal.append(
            "exit",
            "filled",
            NOW,
            {"side": "sell", "fill_price": 100_000, "quantity": 4},
        )
    # Exit may price above the entry-sized notional rule: quantity follows the entry.
    state = await journal.snapshot(NOW)
    assert state.pending == ("exit",)


async def test_stale_unresolved_tick_reads_unconfirmed_notice_without_writing(journal):
    await journal.claim("claim-1", NOW, BUY)
    observed = NOW + timedelta(seconds=10)
    payload = {"reason": "complete_daily_history_unavailable"}
    assert (
        await journal.record_unresolved_observation("claim-1", observed, payload)
        == "send"
    )
    later = observed + timedelta(seconds=61)
    assert (
        await journal.record_unresolved_observation(
            "claim-1", later, {"reason": "partial_fill_unresolved"}
        )
        == "send"
    )
    before = await journal.snapshot(later)
    assert (
        await journal.record_unresolved_observation(
            "claim-1", later - timedelta(seconds=1), payload
        )
        == "unconfirmed"
    )
    assert await journal.snapshot(later) == before


async def test_notice_result_does_not_make_acknowledged_order_unresolved(journal):
    await journal.claim("claim-1", NOW, BUY)
    observed = NOW + timedelta(seconds=10)
    reason = "no_independently_bound_broker_order"
    await journal.record_unresolved_observation("claim-1", observed, {"reason": reason})
    await journal.append("claim-1", "ack", observed, ACK)
    await journal.append(
        "claim-1",
        "unresolved",
        observed,
        {"reason": reason, "notice_delivered": True},
    )
    snapshot = await journal.snapshot(observed)
    assert snapshot.pending == ("claim-1",)
    assert snapshot.unresolved == ()


async def test_notice_receipt_does_not_make_newer_partial_fill_observation_stale(
    journal,
):
    await journal.claim("claim-1", NOW, BUY)
    observed = NOW + timedelta(seconds=10)
    payload = {"reason": "complete_daily_history_unavailable"}
    await journal.record_unresolved_observation("claim-1", observed, payload)
    await journal.append(
        "claim-1",
        "unresolved",
        observed + timedelta(seconds=9),
        payload | {"notice_delivered": True},
    )
    await journal.record_unresolved_observation(
        "claim-1",
        observed + timedelta(seconds=5),
        {
            "reason": "partial_fill_unresolved",
            "filled_quantity": 1,
            "order_quantity": 5,
        },
    )
    snapshot = await journal.snapshot(observed + timedelta(seconds=9))
    assert snapshot.events[-1].payload.get("filled_quantity") == 1

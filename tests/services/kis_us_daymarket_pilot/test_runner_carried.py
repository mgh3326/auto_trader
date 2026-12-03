"""hk 7561: a carried position of one symbol never freezes the other symbols.

On 2026-11-30 a carried NVDA share made every ``run-once --symbol QQQ/SMH``
spend the whole window managing the NVDA exit and return ``position_carried``;
QQQ and SMH were never evaluated. A run manages only the requested symbol's
own position; another symbol's carried share is reported, not managed, and the
requested symbol's entry is still evaluated inside every cap. A cap that
blocks the entry is recorded in the journal and the output.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services.kis_us_daymarket_pilot import runner
from app.services.kis_us_daymarket_pilot.journal import MULTI_POSITION_GATE
from app.services.kis_us_daymarket_pilot.limits import (
    DAILY_LOSS_LIMIT_USD,
    DAILY_ORDER_LIMIT,
    GATE,
    order_quantity,
    reserve_leg_cost,
    worst_case_round_trip_loss,
)
from app.services.kis_us_daymarket_pilot.session import KST

from .fakes import (
    ACCOUNT_REF,
    WINDOW,
    Clock,
    FakeBroker,
    book,
    cancelled_state,
    filled_state,
    memory_journal,
    open_state,
    window_loader,
)

START = datetime(2026, 11, 30, 11, 0, tzinfo=KST)
YESTERDAY = datetime(2026, 11, 27, 16, 40, tzinfo=KST)
NVDA_ENTRY = "p6-20261127-NVDA-buy-01"


@pytest.fixture
def gate_on(monkeypatch):
    """Live gate and the multi-position gate (separately tested off below)."""
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setenv(MULTI_POSITION_GATE, "true")


def _buy(symbol: str, price: str) -> dict:
    return {
        "account_ref": ACCOUNT_REF,
        "symbol": symbol,
        "exchange": "NASD",
        "side": "buy",
        "price": price,
        "quantity": order_quantity(Decimal(price)),
        "entry_signal_id": None,
        "entry_price": None,
    }


async def _carried_nvda(journal, at: datetime = YESTERDAY) -> None:
    """NVDA filled on a previous session; its exit was blocked and reported."""
    await journal.claim(NVDA_ENTRY, at, _buy("NVDA", "181.15"))
    await journal.append(NVDA_ENTRY, "ack", at, {"order_no": "9000000001"})
    await journal.append(NVDA_ENTRY, "filled", at, {"fill_price": "181.15"})
    await journal.report_position(
        NVDA_ENTRY,
        at,
        {
            "symbol": "NVDA",
            "entry_price": "181.15",
            "reason": "blocked_by_loss_sell_guard",
            "quantity": 8,
        },
    )


async def _run(journal, broker, clock, symbol):
    broker.clock = clock
    return await runner.run_once(
        journal,
        symbol=symbol,
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=clock.sleep,
        window_loader=window_loader,
    )


def _entry_blocks(storage):
    return storage.entry_blocks


@pytest.mark.asyncio
async def test_exit_carried_into_the_next_session_is_sent_by_its_own_run(gate_on):
    journal, storage = memory_journal()
    await _carried_nvda(journal)
    snapshot = await journal.snapshot(START)
    assert snapshot.orders_today == 0
    assert [p.symbol for p in snapshot.open_positions] == ["NVDA"]
    broker = FakeBroker(
        states={"0000000001": [filled_state("181.25", side="sell")]},
        average=Decimal("170"),
        held_by_symbol={"NVDA": Decimal(1)},
    )
    result = await _run(journal, broker, Clock(START), "NVDA")
    assert result["status"] == "round_complete"
    assert [(s["side"], s["symbol"]) for s in broker.sent] == [("sell", "NVDA")]
    sell = next(
        e for e in storage.rows if e.kind == "claim" and e.signal_id != NVDA_ENTRY
    )
    assert sell.signal_id == "p6-20261130-NVDA-sell-01"
    assert sell.payload["entry_signal_id"] == NVDA_ENTRY
    after = await journal.snapshot(START)
    assert after.open_positions == ()
    assert after.orders_today == 1
    # Gross 0.10 x 8 counted today; only the sell leg's cost is today's.
    assert [(s["side"], s["quantity"]) for s in broker.sent] == [("sell", 8)]
    assert after.gross_realized_today == Decimal("0.10") * 8


@pytest.mark.asyncio
async def test_requested_symbol_entry_is_evaluated_with_another_symbol_carried(
    gate_on,
):
    journal, storage = memory_journal()
    await _carried_nvda(journal)
    broker = FakeBroker(
        books=[book(bid="500.10", ask="500.20", last="500.15")],
        states={
            "0000000001": [filled_state("500.10")],
            "0000000002": [filled_state("500.20", side="sell")],
        },
        average=Decimal("490"),
        held_by_symbol={"NVDA": Decimal(1)},
    )
    clock = Clock(START)
    result = await _run(journal, broker, clock, "QQQ")
    assert result["status"] == "round_complete"
    assert result["other_open_positions"] == ["NVDA"]
    assert [(s["side"], s["symbol"]) for s in broker.sent] == [
        ("buy", "QQQ"),
        ("sell", "QQQ"),
    ]
    # NVDA's carried exit is not managed by the QQQ run.
    assert "NVDA" not in broker.book_reads
    after = await journal.snapshot(clock())
    assert [p.symbol for p in after.open_positions] == ["NVDA"]
    assert _entry_blocks(storage) == []


@pytest.mark.asyncio
async def test_a_guard_blocked_carried_exit_does_not_spend_the_window(gate_on):
    """The 11-30 failure: NVDA's guard wait consumed every QQQ/SMH run."""
    journal, _ = memory_journal()
    await _carried_nvda(journal)
    broker = FakeBroker(
        books=[book(bid="300.00", ask="300.10", last="300.05")],
        states={"0000000001": [open_state()]},
        held_by_symbol={"NVDA": Decimal(1)},
    )
    clock = Clock(START)
    calls = 0

    async def sleep(seconds):
        nonlocal calls
        calls += 1
        await clock.sleep(seconds)
        if calls == 2:
            broker.states["0000000001"] = [filled_state("300.00")]
            broker.states["0000000002"] = [filled_state("300.10", side="sell")]

    broker.average = Decimal("290")
    broker.clock = clock
    result = await runner.run_once(
        journal,
        symbol="SMH",
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=sleep,
        window_loader=window_loader,
    )
    assert result["status"] == "round_complete"
    assert clock() < START + timedelta(minutes=5)
    assert [s["symbol"] for s in broker.sent] == ["SMH", "SMH"]


@pytest.mark.asyncio
async def test_exit_slot_cap_blocks_entry_and_records_the_reason(gate_on):
    """Eight orders today plus a carried NVDA: 8 + buy + its exit + NVDA's exit
    would be 11 > 10, so the entry is refused (without NVDA, 8 + 2 fits)."""
    journal, storage = memory_journal()
    await _carried_nvda(journal)
    for n in range(DAILY_ORDER_LIMIT - 2):
        signal = f"r{n}"
        await journal.claim(signal, START, _buy("AAPL", "100"))
        await journal.append(signal, "rejected", START, {})
    broker = FakeBroker(held_by_symbol={"NVDA": Decimal(1)})
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "new_order_blocked"
    assert result["reason"] == "exit_slot_reserved"
    assert result["other_open_positions"] == ["NVDA"]
    assert broker.sent == []
    (blocked,) = _entry_blocks(storage)
    assert blocked.payload["symbol"] == "QQQ"
    assert blocked.payload["reason"] == "exit_slot_reserved"
    assert blocked.payload["other_open_positions"] == ["NVDA"]
    # The record is not an order: the count and pending state are unchanged.
    snapshot = await journal.snapshot(START)
    assert snapshot.orders_today == DAILY_ORDER_LIMIT - 2 and snapshot.pending == ()


@pytest.mark.asyncio
async def test_carried_exit_cost_is_reserved_against_the_daily_loss_cap(gate_on):
    journal, storage = memory_journal()
    await _carried_nvda(journal, at=START - timedelta(minutes=30))
    # Net realized today is about -190.75: gross (254 - 290) x 5 = -180 plus
    # three reserved legs. QQQ's own 8-share round trip reserves 7.57 (still
    # inside -200), but NVDA's open 8-share exit leg reserves another 3.86.
    entry, exit_ = "loss-b", "loss-s"
    await journal.claim(entry, START, _buy("AAPL", "290"))
    await journal.append(entry, "ack", START, {"order_no": "8000000001"})
    await journal.append(entry, "filled", START, {"fill_price": "290"})
    await journal.claim(
        exit_,
        START,
        _buy("AAPL", "254")
        | {
            "side": "sell",
            "quantity": 5,  # the entry's floor(1,500 / 290) shares
            "entry_signal_id": entry,
            "entry_price": "290",
        },
    )
    await journal.append(exit_, "ack", START, {"order_no": "8000000002"})
    await journal.append(exit_, "filled", START, {"fill_price": "254"})
    snapshot = await journal.snapshot(START)
    assert not snapshot.daily_loss_limit_reached
    # QQQ's own round trip (8 shares at 181.15) and NVDA's open exit leg.
    own_round_trip = worst_case_round_trip_loss(Decimal("181.15"), 8)
    nvda_exit = reserve_leg_cost(
        side="sell", fill_price=Decimal("181.15"), quantity=8
    ).loss_gate_cost
    assert snapshot.net_realized_today - own_round_trip > -DAILY_LOSS_LIMIT_USD
    assert (
        snapshot.net_realized_today - own_round_trip - nvda_exit
        <= -DAILY_LOSS_LIMIT_USD
    )
    broker = FakeBroker(
        books=[book(bid="181.15", ask="181.25", last="181.20")],
        held_by_symbol={"NVDA": Decimal(1)},
    )
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "new_order_blocked"
    assert result["reason"] == "loss_projection"
    assert broker.sent == []
    assert _entry_blocks(storage)[-1].payload["reason"] == "loss_projection"


@pytest.mark.asyncio
async def test_same_symbol_position_is_still_managed_not_re_entered(gate_on):
    journal, _ = memory_journal()
    await _carried_nvda(journal)
    broker = FakeBroker(
        states={"0000000001": [filled_state("181.25", side="sell")]},
        held_by_symbol={"NVDA": Decimal(1)},
    )
    result = await _run(journal, broker, Clock(START), "NVDA")
    assert result["status"] == "round_complete"
    assert [s["side"] for s in broker.sent] == ["sell"]


@pytest.mark.asyncio
async def test_other_symbols_resting_order_is_polled_once_not_waited_on(gate_on):
    """A resting NVDA exit from an interrupted run blocks the claim (one order
    at a time) but the QQQ run neither waits for it nor manages it."""
    journal, storage = memory_journal()
    await _carried_nvda(journal)
    sell = "p6-20261130-NVDA-sell-01"
    await journal.claim(
        sell,
        START,
        _buy("NVDA", "181.25")
        | {
            "side": "sell",
            "entry_signal_id": NVDA_ENTRY,
            "entry_price": "181.15",
            "window_closes": WINDOW.closes.isoformat(),
        },
    )
    await journal.append(sell, "ack", START, {"order_no": "7000000001"})
    broker = FakeBroker(states={"7000000001": [open_state()]})
    clock = Clock(START)
    result = await _run(journal, broker, clock, "QQQ")
    assert result["status"] == "recovery_required"
    assert result["reason"] == "pending_order"
    assert result["blocking_signal_id"] == sell
    assert result["blocking_symbol"] == "NVDA"
    assert result["recover_with"] == "run-once --symbol NVDA --confirm"
    assert result["cancel_deadline"] == WINDOW.cancel_cutoff.isoformat()
    assert result["cancel_deadline_state"] == "pending"
    assert clock() == START
    assert broker.sent == [] and broker.cancels == []
    assert _entry_blocks(storage)[-1].payload["blocking_signal_id"] == sell


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broker_kwargs", "status", "reason"),
    [
        ({"usd": Decimal("0")}, "insufficient_usd_orderable", "insufficient_usd"),
        ({"usd": None}, "usd_orderable_unknown", "usd_orderable_unknown"),
        (
            {"books": [book(bid="1500.00", ask="1500.01", last="1500.00")]},
            "new_order_blocked",
            "price_above_cap",
        ),
        (
            {"books": [book(bid="181.30", ask="181.25", last="181.27")]},
            "entry_book_unusable",
            "book_crossed_or_empty",
        ),
    ],
)
async def test_entry_refusals_are_separate_recorded_outcomes(
    gate_on, broker_kwargs, status, reason
):
    journal, storage = memory_journal()
    broker = FakeBroker(**broker_kwargs)
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == status
    assert result["reason"] == reason
    assert broker.sent == []
    (blocked,) = _entry_blocks(storage)
    assert blocked.payload["reason"] == reason


@pytest.mark.asyncio
async def test_window_closed_entry_is_recorded(gate_on):
    journal, storage = memory_journal()
    result = await _run(journal, FakeBroker(), Clock(WINDOW.entry_cutoff), "QQQ")
    assert result == {"status": "new_order_blocked", "reason": "entry_window_closed"}
    assert [e.payload["reason"] for e in _entry_blocks(storage)] == [
        "entry_window_closed"
    ]


async def _pending_nvda_buy(journal, at: datetime, closes=WINDOW.closes) -> str:
    signal = f"p6-{at:%Y%m%d}-NVDA-buy-01"
    payload = _buy("NVDA", "181.15")
    if closes is not None:
        payload["window_closes"] = closes.isoformat()
    await journal.claim(signal, at, payload)
    await journal.append(signal, "ack", at, {"order_no": "6000000001"})
    return signal


@pytest.mark.asyncio
async def test_another_symbols_order_is_never_cancelled_by_this_run(gate_on):
    """F r4738814414: past the NVDA buy's cancel cutoff the QQQ run reads
    evidence only and hands the order to NVDA's run with its deadline."""
    journal, storage = memory_journal()
    signal = await _pending_nvda_buy(journal, START)
    broker = FakeBroker(states={"6000000001": [open_state()]})
    clock = Clock(WINDOW.entry_cancel_cutoff + timedelta(minutes=1))
    result = await _run(journal, broker, clock, "QQQ")
    assert broker.cancels == [] and broker.sent == []
    assert result["status"] == "recovery_required"
    assert result["blocking_signal_id"] == signal
    assert result["blocking_side"] == "buy"
    assert result["cancel_deadline"] == WINDOW.entry_cancel_cutoff.isoformat()
    assert result["cancel_deadline_state"] == "elapsed"
    assert all(e.kind != "cancel_claim" for e in storage.rows)


@pytest.mark.asyncio
async def test_another_symbols_fill_is_recorded_and_the_owner_still_exits(gate_on):
    """F r4738814603: a QQQ run records NVDA's fill first; NVDA's own run then
    reads the same evidence without error and sends its exit."""
    journal, storage = memory_journal()
    signal = await _pending_nvda_buy(journal, START)
    broker = FakeBroker(
        books=[book(bid="500.10", ask="500.20", last="500.15")],
        states={
            "6000000001": [filled_state("181.15")],
            "0000000001": [open_state()],
        },
        held_by_symbol={"NVDA": Decimal(1)},
    )
    # The NVDA owner recorded the claim; QQQ observes and records the fill.
    group = [e for e in storage.rows if e.signal_id == signal]
    state = runner._Round(
        journal, broker, Clock(START), Clock(START).sleep, WINDOW, ACCOUNT_REF
    )
    assert await state.recover(group, may_cancel=False) == "filled"
    # The NVDA run read the same pending group before QQQ's write landed.
    assert await state.recover(group) == "filled"
    fills = [e for e in storage.rows if e.signal_id == signal and e.kind == "filled"]
    assert len(fills) == 1
    owner = FakeBroker(
        states={"0000000001": [filled_state("181.25", side="sell")]},
        average=Decimal("170"),
        held_by_symbol={"NVDA": Decimal(1)},
    )
    result = await _run(journal, owner, Clock(START), "NVDA")
    assert result["status"] == "round_complete"
    assert [s["side"] for s in owner.sent] == ["sell"]


@pytest.mark.asyncio
async def test_requested_position_waiting_on_another_order_is_reported_carried(
    gate_on,
):
    """F r4738814640: QQQ holds a share and NVDA has a resting order; the QQQ
    run reports its carried share with the blocking order, not a refused entry."""
    journal, storage = memory_journal()
    entry = "p6-20261130-QQQ-buy-01"
    await journal.claim(entry, START, _buy("QQQ", "500"))
    await journal.append(entry, "ack", START, {"order_no": "5000000001"})
    await journal.append(entry, "filled", START, {"fill_price": "500"})
    signal = "p6-20261130-NVDA-buy-02"
    await journal.claim(signal, START, _buy("NVDA", "181.15"))
    await journal.append(signal, "ack", START, {"order_no": "6000000001"})
    broker = FakeBroker(states={"6000000001": [open_state()]})
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "position_carried"
    assert result["detail"] == "exit_blocked_by_pending_order"
    assert result["blocking_signal_id"] == signal
    assert _entry_blocks(storage) == []
    report = storage.rows[-1]
    assert (report.kind, report.payload["symbol"]) == ("position_report", "QQQ")
    assert report.payload["reason"] == "exit_blocked_by_pending_order"


@pytest.mark.asyncio
async def test_unreadable_cash_is_a_recorded_refusal(gate_on):
    """F r4738814628: a failed margin read refuses the entry and is recorded."""
    journal, storage = memory_journal()

    class CashReadFails(FakeBroker):
        async def usd_orderable(self):
            raise RuntimeError("margin read failed")

    broker = CashReadFails()
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "usd_orderable_unknown"
    assert result["reason"] == "usd_orderable_unreadable"
    assert result["error_type"] == "RuntimeError"
    assert broker.sent == []
    assert [b.reason for b in _entry_blocks(storage)] == ["usd_orderable_unreadable"]


@pytest.mark.asyncio
async def test_multi_position_gate_off_keeps_one_pilot_position(monkeypatch):
    """F r4738814386: a second open symbol needs the default-off gate, so a
    reader that understands it is the rollback target first."""
    monkeypatch.setenv(GATE, "true")
    monkeypatch.delenv(MULTI_POSITION_GATE, raising=False)
    journal, storage = memory_journal()
    await _carried_nvda(journal)
    broker = FakeBroker(held_by_symbol={"NVDA": Decimal(1)})
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "new_order_blocked"
    assert result["reason"] == "other_symbol_position_open"
    assert result["other_open_positions"] == ["NVDA"]
    assert broker.sent == []
    # The refusal never enters the event journal an older runner reads.
    assert {e.kind for e in storage.rows} == {
        "claim",
        "ack",
        "filled",
        "position_report",
    }
    assert [b.reason for b in _entry_blocks(storage)] == ["other_symbol_position_open"]


class _RaceBroker(FakeBroker):
    """Lets another run commit terminal evidence at a chosen point of a cancel."""

    journal = None
    race_at = "before_claim"  # or "before_ack"
    race_kind = "filled"

    async def _race(self, order_no):
        signal = "p6-20261130-NVDA-buy-01"
        payload = (
            {"fill_price": "181.15", "filled_qty": 8}
            if self.race_kind == "filled"
            else {"broker_status": "cancelled"}
        )
        await self.journal.append(signal, self.race_kind, self.clock(), payload)
        self.states[order_no] = [
            filled_state("181.15") if self.race_kind == "filled" else cancelled_state()
        ]

    async def cancel(self, *, order_no, symbol, exchange, quantity, before_send):
        if self.race_at == "before_claim":
            await self._race(order_no)
        result = await super().cancel(
            order_no=order_no,
            symbol=symbol,
            exchange=exchange,
            quantity=quantity,
            before_send=before_send,
        )
        if self.race_at == "before_ack":
            await self._race(order_no)
        return result


async def _owner_at_cancel_cutoff(race_at, race_kind="filled"):
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cancel_cutoff + timedelta(seconds=1))
    await _pending_nvda_buy(journal, START)
    broker = _RaceBroker(
        states={
            "6000000001": [open_state()],
            "0000000001": [filled_state("181.25", side="sell")],
        },
        average=Decimal("170"),
        held_by_symbol={"NVDA": Decimal(1)},
    )
    broker.journal, broker.race_at, broker.race_kind = journal, race_at, race_kind
    # The fake numbers its own orders from 1; the pending buy is 6000000001.
    result = await _run(journal, broker, clock, "NVDA")
    return result, broker, storage


@pytest.mark.asyncio
async def test_fill_recorded_before_the_owners_cancel_claim_leads_to_its_exit(gate_on):
    """F r4738945112/r4738945715: terminal evidence wins the race with the
    cancel claim; the owner applies the fill and exits, sending no cancel."""
    result, broker, storage = await _owner_at_cancel_cutoff("before_claim")
    assert result["status"] == "round_complete"
    assert broker.cancels == []
    assert [s["side"] for s in broker.sent] == ["sell"]
    assert all(e.kind != "cancel_claim" for e in storage.rows)


@pytest.mark.asyncio
async def test_fill_recorded_before_the_cancel_ack_leads_to_the_exit(gate_on):
    """F r4738945112: terminal evidence lands after the cancel was sent but
    before its ACK row; the owner still applies the fill and exits."""
    result, broker, storage = await _owner_at_cancel_cutoff("before_ack")
    assert result["status"] == "round_complete"
    assert len(broker.cancels) == 1
    assert [s["side"] for s in broker.sent] == ["sell"]
    assert all(e.kind != "cancel_ack" for e in storage.rows)


@pytest.mark.asyncio
async def test_no_fill_recorded_before_the_cancel_claim_is_entry_not_filled(gate_on):
    result, broker, _ = await _owner_at_cancel_cutoff("before_claim", "cancelled")
    assert result == {
        "status": "entry_not_filled",
        "signal_id": "p6-20261130-NVDA-buy-01",
    }
    assert broker.cancels == [] and broker.sent == []


@pytest.mark.asyncio
async def test_a_foreign_zero_fill_record_is_not_reported_as_round_complete(gate_on):
    """F r4738945119: after the owner's ACK another run records a zero-fill
    outcome; the owner reports entry_not_filled with its signal ID."""
    journal, _ = memory_journal()
    clock = Clock(START)

    class ForeignCancels(FakeBroker):
        async def order_state(self, *, order_no, **kwargs):
            group = (await journal.snapshot(clock())).events
            if not any(e.kind == "cancelled" for e in group):
                await journal.append(
                    "p6-20261130-QQQ-buy-01",
                    "cancelled",
                    clock(),
                    {"broker_status": "cancelled"},
                )
            return None  # this run's own read is unavailable

    broker = ForeignCancels()
    result = await _run(journal, broker, clock, "QQQ")
    assert result == {
        "status": "entry_not_filled",
        "signal_id": "p6-20261130-QQQ-buy-01",
    }
    assert [s["side"] for s in broker.sent] == ["buy"]


@pytest.mark.asyncio
async def test_closed_day_with_a_held_share_reports_it_carried(gate_on):
    """F r4738945140: no window and a held NVDA share: carried, not a refusal."""
    journal, storage = memory_journal()
    await _carried_nvda(journal)

    async def closed(now):
        return None

    result = await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=FakeBroker(),
        clock=Clock(START),
        window_loader=closed,
    )
    assert result["status"] == "position_carried"
    assert result["detail"] == "no_day_market_window"
    assert result["signal_id"] == NVDA_ENTRY
    assert _entry_blocks(storage) == []
    assert storage.rows[-1].payload["reason"] == "no_day_market_window"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closes", "deadline", "state_"),
    [
        (
            datetime(2026, 11, 27, 17, 30, tzinfo=KST),
            datetime(2026, 11, 27, 17, 10, tzinfo=KST).isoformat(),
            "elapsed",
        ),
        (None, None, "unknown"),
    ],
)
async def test_handoff_deadline_is_the_orders_own(gate_on, closes, deadline, state_):
    """F r4738945126/r4738945727: an order claimed in an earlier session hands
    off with its own (elapsed) deadline, or unknown without a stored close."""
    journal, _ = memory_journal()
    await _pending_nvda_buy(journal, YESTERDAY, closes=closes)
    broker = FakeBroker(states={"6000000001": [None]})
    result = await _run(journal, broker, Clock(START), "QQQ")
    assert result["status"] == "recovery_required"
    assert result["cancel_deadline"] == deadline
    assert result["cancel_deadline_state"] == state_
    assert broker.cancels == [] and broker.sent == []

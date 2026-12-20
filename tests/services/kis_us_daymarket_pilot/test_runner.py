"""Foreground P6 round with a fake broker and an in-memory journal."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services.kis_us_daymarket_pilot import runner
from app.services.kis_us_daymarket_pilot.limits import GATE
from app.services.kis_us_daymarket_pilot.session import KST

from .fakes import (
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


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setenv(GATE, "true")


async def _run(journal, broker, clock, symbol="NVDA"):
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


def _kinds(storage):
    return [(event.signal_id, event.kind) for event in storage.rows]


@pytest.mark.asyncio
async def test_global_kill_refuses_entry_without_creating_claim(gate_on, monkeypatch):
    journal, storage = memory_journal()
    broker = FakeBroker()

    async def killed(**kwargs):
        return True

    monkeypatch.setattr(journal, "global_kill_blocked", killed)
    result = await _run(journal, broker, Clock(START))
    assert result == {"status": "new_order_blocked", "reason": "global_loss_kill"}
    assert not broker.sent
    assert not storage.rows
    assert [block.reason for block in storage.entry_blocks] == ["global_loss_kill"]


@pytest.mark.asyncio
async def test_dry_run_never_touches_broker_or_journal(monkeypatch):
    monkeypatch.delenv(GATE, raising=False)
    journal, storage = memory_journal()
    result = await runner.run_once(
        journal,
        symbol="NVDA",
        broker=FakeBroker(),
        clock=Clock(START),
        window_loader=window_loader,
    )
    assert result["mode"] == "dry_run"
    assert result["accepts_entry"] is True
    assert storage.rows == []


@pytest.mark.asyncio
async def test_confirm_without_exact_gate_is_refused(monkeypatch):
    monkeypatch.setenv(GATE, "TRUE")
    journal, _ = memory_journal()
    broker = FakeBroker()
    with pytest.raises(PermissionError):
        await _run(journal, broker, Clock(START))
    assert broker.sent == []


@pytest.mark.asyncio
async def test_symbol_outside_the_locked_set_is_refused(gate_on):
    journal, _ = memory_journal()
    with pytest.raises(ValueError):
        await _run(journal, FakeBroker(), Clock(START), symbol="ZZZZ")


@pytest.mark.asyncio
@pytest.mark.parametrize("book_prices", [("181.15", "181.25"), ("181.154", "181.254")])
async def test_full_round_buys_at_bid_and_sells_at_ask(gate_on, book_prices):
    journal, storage = memory_journal()
    broker = FakeBroker(
        books=[book(*book_prices)],
        states={
            "0000000001": [open_state(), filled_state("181.15")],
            "0000000002": [filled_state("181.25", side="sell")],
        },
        average=Decimal("170"),
    )
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "round_complete"
    assert [(s["side"], s["price"]) for s in broker.sent] == [
        ("buy", Decimal("181.15")),
        ("sell", Decimal("181.25")),
    ]
    buy, sell = "p6-20261130-NVDA-buy-01", "p6-20261130-NVDA-sell-02"
    assert _kinds(storage) == [
        (buy, "claim"),
        (buy, "ack"),
        (buy, "filled"),
        (sell, "claim"),
        (sell, "ack"),
        (sell, "filled"),
    ]
    assert [row["signal_id"] for row in broker.ledger] == [buy, sell]
    assert [
        event.payload["price"] for event in storage.rows if event.kind == "claim"
    ] == ["181.15", "181.25"]
    # floor(1,500 / 181.15) = 8 whole shares, sold back in full.
    assert [s["quantity"] for s in broker.sent] == [8, 8]
    assert [
        event.payload["quantity"] for event in storage.rows if event.kind == "claim"
    ] == [8, 8]
    snapshot = await journal.snapshot(START)
    assert snapshot.open_positions == ()
    assert snapshot.gross_realized_today == Decimal("0.10") * 8


@pytest.mark.asyncio
async def test_unknown_send_is_never_resent_and_blocks(gate_on, monkeypatch):
    journal, storage = memory_journal()
    broker = FakeBroker(submits=["unknown"])
    clock = Clock(START)
    first = await _run(journal, broker, clock)
    assert first["status"] == "unresolved_send"

    async def skip_admission_check(**kwargs):
        pytest.fail("pending recovery must come before the entry check")

    monkeypatch.setattr(journal, "global_kill_blocked", skip_admission_check)
    second = await _run(journal, broker, clock)
    assert second["status"] == "unresolved"
    assert len(broker.sent) == 1
    assert [kind for _, kind in _kinds(storage)] == ["claim", "unresolved"]


@pytest.mark.asyncio
async def test_unfilled_buy_is_cancelled_before_the_window_closes(gate_on):
    journal, storage = memory_journal()
    clock = Clock(START)
    broker = FakeBroker(states={"0000000001": [open_state()]})

    async def sleep(seconds):
        await clock.sleep(seconds)
        if broker.cancels:
            broker.states["0000000001"] = [cancelled_state()]

    broker.clock = clock
    result = await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=sleep,
        window_loader=window_loader,
    )
    assert result["status"] == "entry_not_filled"
    assert broker.cancels == [
        {"order_no": "0000000001", "symbol": "NVDA", "quantity": 8}
    ]
    cancel_claim = next(e for e in storage.rows if e.kind == "cancel_claim")
    # An entry is cancelled while its exit could still be sent.
    assert WINDOW.entry_cancel_cutoff <= cancel_claim.at < WINDOW.new_order_cutoff
    assert [kind for _, kind in _kinds(storage)][-1] == "cancelled"
    assert len(broker.sent) == 1


@pytest.mark.asyncio
async def test_loss_sell_guard_blocks_exit_and_reports_the_carried_share(gate_on):
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(
        states={"0000000001": [filled_state("181.15")]},
        average=Decimal("181.15"),  # ask 181.25 < 181.15 * 1.01
    )
    result = await _run(journal, broker, clock)
    assert result["status"] == "position_carried"
    assert result["detail"] == "blocked_by_loss_sell_guard"
    assert [s["side"] for s in broker.sent] == ["buy"]
    report = storage.rows[-1]
    assert report.kind == "position_report"
    assert report.payload["symbol"] == "NVDA"
    # The guard's decision is recorded with its evidence, never overridden.
    assert report.payload["reason"] == "blocked_by_loss_sell_guard"
    assert report.payload["quantity"] == 8
    assert report.payload["exit_price"] == "181.25"
    assert report.payload["account_average"] == "181.15"
    assert [s["side"] for s in broker.sent] == ["buy"]


@pytest.mark.asyncio
async def test_unknown_average_price_refuses_the_exit(gate_on):
    journal, _ = memory_journal()
    broker = FakeBroker(states={"0000000001": [filled_state("181.15")]}, average=None)
    result = await _run(journal, broker, Clock(START))
    assert result["detail"] == "loss_guard_average_unknown"
    assert [s["side"] for s in broker.sent] == ["buy"]


@pytest.mark.asyncio
async def test_outside_new_order_window_sends_nothing(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker()
    result = await _run(journal, broker, Clock(WINDOW.new_order_cutoff))
    assert result["status"] == "new_order_blocked"
    assert broker.sent == []
    # The refusal is recorded (hk 7561) outside the event journal; not an order.
    assert storage.rows == []
    assert [(b.signal_id, b.reason) for b in storage.entry_blocks] == [
        ("p6-20261130-NVDA-entry", "entry_window_closed")
    ]


@pytest.mark.asyncio
async def test_no_window_means_no_order(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker()

    async def closed(now):
        return None

    result = await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=broker,
        clock=Clock(START),
        window_loader=closed,
    )
    assert result == {
        "status": "no_day_market_window",
        "reason": "no_day_market_window",
    }
    assert broker.sent == []
    assert storage.rows == []
    assert [b.reason for b in storage.entry_blocks] == ["no_day_market_window"]


@pytest.mark.asyncio
async def test_book_above_price_cap_is_refused(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker(books=[book(bid="1500.00", ask="1500.01", last="1500.00")])
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "new_order_blocked"
    assert result["reason"] == "price_above_cap"
    assert broker.sent == [] and storage.rows == []
    assert [b.reason for b in storage.entry_blocks] == ["price_above_cap"]


@pytest.mark.asyncio
async def test_proven_rejection_frees_the_pilot(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker(submits=["rejected"])
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "buy_rejected"
    assert [kind for _, kind in _kinds(storage)] == ["claim", "rejected"]
    assert (await journal.snapshot(START)).pending == ()


@pytest.mark.asyncio
async def test_killed_pilot_sends_nothing(gate_on):
    journal, _ = memory_journal()
    await journal.kill(START)
    broker = FakeBroker()
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "new_order_blocked"
    assert broker.sent == []


@pytest.mark.asyncio
async def test_readiness_only_reads(monkeypatch):
    monkeypatch.delenv(GATE, raising=False)
    broker = FakeBroker()
    report = await runner.readiness(
        broker, clock=Clock(START), window_loader=window_loader
    )
    assert report["gate_enabled"] is False
    assert report["usd_orderable"] == "2000"
    assert report["quotes"]["NVDA"]["bid"] == "181.15"
    assert broker.sent == [] and broker.cancels == []


@pytest.mark.asyncio
async def test_entry_fill_before_its_cancel_cutoff_still_gets_an_exit(gate_on):
    """Finding 3: a buy filling just before its own cancel still exits."""
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(states={"0000000001": [open_state()]})

    async def sleep(seconds):
        await clock.sleep(seconds)
        if clock.now >= WINDOW.entry_cancel_cutoff - timedelta(seconds=10):
            broker.states["0000000001"] = [filled_state("181.15")]
            broker.states["0000000002"] = [filled_state("181.25", side="sell")]

    broker.clock = clock
    result = await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=sleep,
        window_loader=window_loader,
    )
    assert result["status"] == "round_complete"
    assert [s["side"] for s in broker.sent] == ["buy", "sell"]
    assert broker.cancels == []


@pytest.mark.asyncio
async def test_held_symbol_still_allows_an_add_on_entry(gate_on):
    """hk 8217: entry is allowed when the account already holds the symbol."""
    journal, storage = memory_journal()
    broker = FakeBroker(
        held=Decimal(3),
        states={
            "0000000001": [filled_state("181.15")],
            "0000000002": [filled_state("181.25", side="sell")],
        },
        average=Decimal("170"),
    )
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "round_complete"
    # The pilot buys its own sized quantity and sells exactly that, not 3 + 8.
    assert [(s["side"], s["quantity"]) for s in broker.sent] == [
        ("buy", 8),
        ("sell", 8),
    ]
    claim = next(e for e in storage.rows if e.kind == "claim")
    assert claim.payload["quantity"] == 8
    assert (await journal.snapshot(START)).open_positions == ()


@pytest.mark.asyncio
async def test_unreadable_holdings_still_refuse_entry(gate_on):
    journal, storage = memory_journal()
    unreadable = FakeBroker(held=RuntimeError("read failed"))
    result = await _run(journal, unreadable, Clock(START))
    assert result["status"] == "holdings_unreadable"
    assert unreadable.sent == [] and storage.rows == []
    assert [b.reason for b in storage.entry_blocks] == ["holdings_unreadable"]


@pytest.mark.asyncio
async def test_add_on_exit_sells_only_the_pilots_quantity_even_when_guard_holds(
    gate_on,
):
    """The pilot never sells account shares it did not buy; the guard decides."""
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(
        held=Decimal(50),
        states={"0000000001": [filled_state("181.15")]},
        # The account average includes the 50 older shares: ask 181.25 is
        # below 1.01 x 190, so the unchanged guard blocks the exit.
        average=Decimal("190"),
    )
    result = await _run(journal, broker, clock)
    assert result["status"] == "position_carried"
    assert result["detail"] == "blocked_by_loss_sell_guard"
    assert [(s["side"], s["quantity"]) for s in broker.sent] == [("buy", 8)]
    report = storage.rows[-1]
    assert report.kind == "position_report"
    assert report.payload["reason"] == "blocked_by_loss_sell_guard"
    assert report.payload["quantity"] == 8  # the pilot's, not 58
    assert report.payload["account_average"] == "190"
    position = (await journal.snapshot(clock.now)).position_for("NVDA")
    assert position is not None and position.quantity == 8


@pytest.mark.asyncio
async def test_fill_evidence_of_another_quantity_is_not_journaled(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker(
        states={"0000000001": [filled_state("181.15")]}, fill_quantity=1
    )
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "unresolved"
    assert "filled" not in [kind for _, kind in _kinds(storage)]


@pytest.mark.asyncio
async def test_entry_needs_cash_for_the_whole_sized_order(gate_on):
    journal, storage = memory_journal()
    # 8 x 181.15 = 1,449.20 USD needed; 181.15 alone would have been enough.
    broker = FakeBroker(usd=Decimal("1000"))
    result = await _run(journal, broker, Clock(START))
    assert result["status"] == "insufficient_usd_orderable"
    assert result["quantity"] == 8
    assert broker.sent == [] and storage.rows == []


@pytest.mark.asyncio
async def test_share_at_the_cap_is_one_share(gate_on):
    journal, storage = memory_journal()
    broker = FakeBroker(
        books=[book(bid="1500.00", ask="1500.00", last="1500.00")],
        usd=Decimal("1500"),
        states={"0000000001": [open_state()]},
    )
    clock = Clock(START)
    broker.clock = clock
    await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=clock.sleep,
        window_loader=window_loader,
    )
    assert [(s["side"], s["quantity"], s["price"]) for s in broker.sent][0] == (
        "buy",
        1,
        Decimal("1500.00"),
    )


@pytest.mark.asyncio
async def test_exit_is_never_sent_below_the_pilot_entry(gate_on):
    """Finding 2: the guard alone (low account average) would allow this ask."""
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(
        books=[book(), book(bid="181.00", ask="181.10", last="181.05")],
        states={"0000000001": [filled_state("181.15")]},
        average=Decimal("100"),
    )
    result = await _run(journal, broker, clock)
    assert result["status"] == "position_carried"
    assert result["detail"] == "exit_below_entry"
    assert [s["side"] for s in broker.sent] == ["buy"]
    assert storage.rows[-1].kind == "position_report"


@pytest.mark.asyncio
async def test_exit_above_entry_cap_can_close_the_position(gate_on):
    """Entry cap must not prevent an appreciated share from being sold."""
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(
        books=[
            book(bid="990.00", ask="990.10", last="990.05"),
            book(bid="1000.00", ask="1000.10", last="1000.05"),
        ],
        states={
            "0000000001": [filled_state("990.00")],
            "0000000002": [filled_state("1000.10", side="sell")],
        },
        average=Decimal("990.00"),
    )
    result = await _run(journal, broker, clock)
    assert result["status"] == "round_complete"
    assert [(order["side"], order["price"]) for order in broker.sent] == [
        ("buy", Decimal("990.00")),
        ("sell", Decimal("1000.10")),
    ]
    assert (await journal.snapshot(clock())).open_positions == ()
    assert all(event.kind != "position_report" for event in storage.rows)


@pytest.mark.asyncio
async def test_invalid_exit_book_reports_the_carried_share(gate_on):
    journal, storage = memory_journal()
    clock = Clock(WINDOW.entry_cutoff - timedelta(minutes=1))
    broker = FakeBroker(
        books=[book(), book(bid="181.10", ask="181.00", last="181.05")],
        states={"0000000001": [filled_state("181.15")]},
    )
    result = await _run(journal, broker, clock)
    assert result["status"] == "position_carried"
    assert result["detail"] == "exit_book_unusable"
    assert storage.rows[-1].kind == "position_report"


@pytest.mark.asyncio
async def test_partial_fill_stays_unresolved_and_reports_once_per_claim(gate_on):
    from app.services.kis_us_daymarket_pilot.broker import OrderState

    journal, storage = memory_journal()
    broker = FakeBroker(
        states={
            "0000000001": [OrderState("partial_fill", 3, 0, None, {})],
        }
    )
    clock = Clock(START)
    for _ in range(2):
        result = await _run(journal, broker, clock)
        assert result["status"] == "unresolved"
        assert result["detail"] == "unresolved_partial_fill"
        assert [row["side"] for row in broker.sent] == ["buy"]
        assert broker.cancels == []
    reports = [row for row in storage.rows if row.kind == "position_report"]
    assert len(reports) == 1
    assert reports[0].signal_id == "p6-20261130-NVDA-buy-01"
    assert reports[0].payload == {
        "symbol": "NVDA",
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 8,
    }
    snapshot = await journal.snapshot(clock())
    assert snapshot.pending == ("p6-20261130-NVDA-buy-01",)
    assert all(row.kind != "filled" for row in storage.rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("failure", ["claim", "window"])
async def test_pre_send_hook_refusals_report_new_order_blocked(
    gate_on, monkeypatch, side, failure
):
    from .test_broker import FakeClient, KisDaymarketBroker

    journal, storage = memory_journal()
    clock = Clock(START)
    broker = FakeBroker(states={"0000000001": [filled_state("181.15")]})
    client = FakeClient()
    adapter = KisDaymarketBroker(client)
    claim = journal.claim
    fake_submit = broker.submit

    async def claim_or_block(signal, now, payload):
        if payload["side"] == side and failure == "claim":
            raise runner.PilotJournalBlocked("order limit", "daily_order_limit")
        await claim(signal, now, payload)

    async def submit(**kwargs):
        if kwargs["side"] != side:
            return await fake_submit(**kwargs)
        if failure == "window":
            clock.now = WINDOW.new_order_cutoff
        return await adapter.submit(**kwargs)

    from app.services import protected_quantity_service

    async def no_lease(**kwargs):
        return None

    monkeypatch.setattr(protected_quantity_service, "prepare_live_sell_lease", no_lease)
    monkeypatch.setattr(journal, "claim", claim_or_block)
    monkeypatch.setattr(broker, "submit", submit)
    reason = "daily_order_limit" if failure == "claim" else "window_closed_at_dispatch"
    expected: dict[str, str | bool] = {"status": "new_order_blocked", "reason": reason}
    if side == "sell":
        expected["position_carried"] = True
    assert await _run(journal, broker, clock) == expected
    assert client.posts == []
    assert all(
        event.payload["side"] != side for event in storage.rows if event.kind == "claim"
    )
    if side == "sell":
        assert storage.rows[-1].kind == "position_report"
        assert storage.rows[-1].payload["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["average_holdings", "holdings", "lease"])
async def test_sell_check_error_reports_open_position(gate_on, monkeypatch, failure):
    from unittest.mock import AsyncMock

    from app.services import protected_quantity_service
    from app.services.kis_us_daymarket_pilot import broker as broker_mod

    from .test_broker import FakeClient, Lease

    journal, storage = memory_journal()
    broker = FakeBroker(states={"0000000001": [filled_state("181.15")]})
    client = FakeClient()
    adapter = broker_mod.KisDaymarketBroker(client)
    lease = Lease(allowed=True)
    holdings = AsyncMock(return_value={"total_quantity": 8})
    error = RuntimeError("check unavailable")
    if failure in {"average_holdings", "holdings"}:
        holdings.side_effect = error
    else:
        monkeypatch.setattr(lease, "evaluate", AsyncMock(side_effect=error))
    monkeypatch.setattr(broker_mod, "_holdings", holdings)
    monkeypatch.setattr(
        protected_quantity_service,
        "prepare_live_sell_lease",
        AsyncMock(return_value=lease),
    )
    fake_submit = broker.submit

    async def submit(**kwargs):
        if kwargs["side"] == "sell":
            return await adapter.submit(**kwargs)
        return await fake_submit(**kwargs)

    monkeypatch.setattr(broker, "submit", submit)
    if failure == "average_holdings":
        monkeypatch.setattr(broker, "average_price", adapter.average_price)
    reason = (
        "exit_lease_unreadable" if failure == "lease" else "exit_holdings_unreadable"
    )
    assert await _run(journal, broker, Clock(START)) == {
        "status": "position_carried",
        "detail": reason,
        "signal_id": "p6-20261130-NVDA-buy-01",
    }
    assert client.posts == []
    assert lease.released is (failure != "average_holdings")
    assert [event.kind for event in storage.rows] == [
        "claim",
        "ack",
        "filled",
        "position_report",
    ]
    assert storage.rows[-1].payload["reason"] == reason
    assert storage.rows[-1].payload["error_type"] == "RuntimeError"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("token refresh"), PermissionError("cache miss")]
)
async def test_token_failure_before_sell_hook_reports_position(
    gate_on, monkeypatch, error
):
    from unittest.mock import AsyncMock

    from app.services import protected_quantity_service

    from .test_broker import FakeClient, KisDaymarketBroker

    journal, storage = memory_journal()
    broker = FakeBroker(states={"0000000001": [filled_state("181.15")]})
    client = FakeClient()
    token = AsyncMock(side_effect=error)
    monkeypatch.setattr(client, "_ensure_token", token)
    monkeypatch.setattr(
        protected_quantity_service,
        "prepare_live_sell_lease",
        AsyncMock(return_value=None),
    )
    adapter = KisDaymarketBroker(client)
    fake_submit = broker.submit

    async def submit(**kwargs):
        if kwargs["side"] == "sell":
            return await adapter.submit(**kwargs)
        return await fake_submit(**kwargs)

    monkeypatch.setattr(broker, "submit", submit)
    assert await _run(journal, broker, Clock(START)) == {
        "status": "position_carried",
        "detail": "sell_not_sent",
    }
    token.assert_awaited_once()
    assert client.posts == []
    assert [event.kind for event in storage.rows] == [
        "claim",
        "ack",
        "filled",
        "position_report",
    ]
    assert storage.rows[-1].payload["reason"] == "exit_sell_not_sent"

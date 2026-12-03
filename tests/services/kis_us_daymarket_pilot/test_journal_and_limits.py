"""Durable admission rules, loss accounting, session window and locked limits."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.brokers.toss.market_calendar import (
    TossMarketCalendar,
    TossSessionWindow,
    TossUsMarketDay,
)
from app.services.kis_us_daymarket_pilot import limits
from app.services.kis_us_daymarket_pilot.journal import PilotJournalBlocked
from app.services.kis_us_daymarket_pilot.limits import (
    DAILY_LOSS_LIMIT_USD,
    DAILY_ORDER_LIMIT,
    ORDER_NOTIONAL_USD,
    PRICE_CAP_USD,
    assert_limits_locked,
    order_quantity,
    reserve_leg_cost,
    worst_case_round_trip_loss,
)
from app.services.kis_us_daymarket_pilot.session import KST, window_for

from .fakes import ACCOUNT_REF, memory_journal

NOW = datetime(2026, 11, 30, 11, 0, tzinfo=KST)


class _Claim(dict):
    """A buy claim whose quantity follows its price, as the runner sizes it."""

    def __or__(self, other):
        merged = _Claim(dict(self) | dict(other))
        if (
            merged.get("side") == "buy"
            and "quantity" not in other
            and isinstance(merged.get("price"), str)
        ):
            merged["quantity"] = order_quantity(Decimal(merged["price"]))
        return merged


BUY = _Claim(
    {
        "account_ref": ACCOUNT_REF,
        "symbol": "NVDA",
        "exchange": "NASD",
        "side": "buy",
        "price": "181.15",
        "quantity": 8,  # floor(1,500 / 181.15)
        "entry_signal_id": None,
        "entry_price": None,
    }
)


def _sell(entry: str, entry_price: str, price: str) -> dict:
    # A sell sells exactly the entry's journaled quantity.
    return dict(BUY) | {
        "side": "sell",
        "price": price,
        "quantity": order_quantity(Decimal(entry_price)),
        "entry_signal_id": entry,
        "entry_price": entry_price,
    }


async def _round_trip(journal, n: int, buy: str, sell: str, at: datetime) -> None:
    entry = f"b{n}"
    await journal.claim(entry, at, BUY | {"price": buy})
    await journal.append(entry, "ack", at, {"order_no": f"1{n}"})
    await journal.append(entry, "filled", at, {"fill_price": buy})
    exit_ = f"s{n}"
    await journal.claim(exit_, at, _sell(entry, buy, sell))
    await journal.append(exit_, "ack", at, {"order_no": f"2{n}"})
    await journal.append(exit_, "filled", at, {"fill_price": sell})


@pytest.mark.asyncio
async def test_pending_or_unresolved_order_blocks_every_new_claim():
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY)
    await journal.append("b1", "unresolved", NOW, {"reason": "send_outcome_unknown"})
    snapshot = await journal.snapshot(NOW)
    assert snapshot.unresolved == ("b1",)
    with pytest.raises(PilotJournalBlocked, match="pending"):
        await journal.claim("b2", NOW, BUY)
    with pytest.raises(PilotJournalBlocked, match="already claimed"):
        await journal.claim("b1", NOW, BUY)


@pytest.mark.asyncio
async def test_kill_blocks_and_is_idempotent():
    journal, storage = memory_journal()
    await journal.kill(NOW)
    await journal.kill(NOW)
    assert [e.kind for e in storage.rows] == ["kill"]
    with pytest.raises(PilotJournalBlocked, match="killed"):
        await journal.claim("b1", NOW, BUY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"symbol": "ZZZZ"}, ValueError),
        ({"quantity": 2}, ValueError),
        ({"price": "1500.01"}, ValueError),
        ({"quantity": 1}, ValueError),  # 181.15 USD sizes to 8 shares, not 1
        ({"price": 181.15}, ValueError),
        ({"account_ref": "short"}, ValueError),
        ({"exchange": "SEHK"}, ValueError),
    ],
)
async def test_claim_shape_is_locked(change, error):
    journal, _ = memory_journal()
    with pytest.raises(error):
        await journal.claim("b1", NOW, BUY | change)


@pytest.mark.asyncio
async def test_sell_must_match_the_open_entry_and_buy_waits_for_exit():
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY)
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    await journal.append("b1", "filled", NOW, {"fill_price": "181.15"})
    snapshot = await journal.snapshot(NOW)
    assert snapshot.position_for("NVDA").signal_id == "b1"
    assert snapshot.position_for("NVDA").quantity == 8
    with pytest.raises(PilotJournalBlocked, match="open position") as exc:
        await journal.claim("b2", NOW, BUY)
    assert exc.value.code == "open_position_in_symbol"
    with pytest.raises(PilotJournalBlocked, match="open filled"):
        await journal.claim("s1", NOW, _sell("other", "181.15", "182"))
    await journal.claim("s1", NOW, _sell("b1", "181.15", "182"))


@pytest.mark.asyncio
async def test_legacy_claim_accepts_fill_at_rounded_wire_limit():
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY | {"price": "181.146"})
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    await journal.append("b1", "filled", NOW, {"fill_price": "181.15"})
    snapshot = await journal.snapshot(NOW)
    assert snapshot.position_for("NVDA").entry_price == Decimal("181.15")


@pytest.mark.asyncio
async def test_fill_requires_ack_and_respects_the_limit():
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY)
    with pytest.raises(PilotJournalBlocked, match="confirmed order"):
        await journal.append("b1", "filled", NOW, {"fill_price": "181"})
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    with pytest.raises(ValueError, match="contradicts"):
        await journal.append("b1", "filled", NOW, {"fill_price": "181.16"})
    with pytest.raises(PilotJournalBlocked, match="identity changed"):
        await journal.append("b1", "ack", NOW, {"order_no": "2"})
    await journal.append("b1", "cancel_claim", NOW, {"order_no": "1"})
    with pytest.raises(PilotJournalBlocked):
        await journal.append("b1", "cancel_claim", NOW, {"order_no": "1"})


@pytest.mark.asyncio
async def test_daily_order_limit_keeps_an_exit_slot():
    journal, _ = memory_journal()
    for n in range(DAILY_ORDER_LIMIT // 2 - 1):
        await _round_trip(journal, n, "100", "101", NOW)
    snapshot = await journal.snapshot(NOW)
    assert snapshot.orders_today == DAILY_ORDER_LIMIT - 2
    await journal.claim("b9", NOW, BUY | {"price": "100"})
    await journal.append("b9", "rejected", NOW, {})
    snapshot = await journal.snapshot(NOW)
    assert snapshot.orders_today == DAILY_ORDER_LIMIT - 1
    with pytest.raises(PilotJournalBlocked, match="exit slot"):
        await journal.claim("b10", NOW, BUY | {"price": "100"})
    tomorrow = NOW + timedelta(days=1)
    assert (await journal.snapshot(tomorrow)).orders_today == 0


@pytest.mark.asyncio
async def test_daily_loss_limit_counts_costs_and_projects_the_next_round():
    journal, _ = memory_journal()
    await _round_trip(journal, 1, "290", "252", NOW)
    snapshot = await journal.snapshot(NOW)
    # 5 shares (floor(1,500 / 290)): gross (252 - 290) x 5 = -190, with both
    # legs' reserved costs scaled to the 5-share notional.
    buy = reserve_leg_cost(side="buy", fill_price=Decimal("290"), quantity=5)
    sell = reserve_leg_cost(side="sell", fill_price=Decimal("252"), quantity=5)
    assert snapshot.gross_realized_today == Decimal("-190")
    assert snapshot.net_realized_today == Decimal("-190") - (
        buy.loss_gate_cost + sell.loss_gate_cost
    )
    assert Decimal("-200") < snapshot.net_realized_today
    assert not snapshot.daily_loss_limit_reached
    with pytest.raises(PilotJournalBlocked, match="could breach"):
        await journal.claim("b2", NOW, BUY | {"price": "290"})


@pytest.mark.asyncio
async def test_daily_loss_limit_reached_blocks_new_claims():
    journal, _ = memory_journal()
    await _round_trip(journal, 1, "290", "250", NOW)
    # gross (250 - 290) x 5 = -200 before any cost.
    assert (await journal.snapshot(NOW)).daily_loss_limit_reached
    with pytest.raises(PilotJournalBlocked, match="daily loss"):
        await journal.claim("b2", NOW, BUY | {"price": "1"})


@pytest.mark.asyncio
async def test_pilot_period_end_and_account_binding():
    journal, _ = memory_journal()
    with pytest.raises(PilotJournalBlocked, match="ended"):
        await journal.claim("b1", datetime(2027, 1, 1, 11, tzinfo=KST), BUY)
    await journal.claim("b1", NOW, BUY)
    await journal.append("b1", "rejected", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="binding"):
        await journal.claim("b2", NOW, BUY | {"account_ref": "b" * 64})


def test_leg_cost_reservation_is_conservative():
    buy = reserve_leg_cost(side="buy", fill_price=Decimal("181.15"))
    sell = reserve_leg_cost(side="sell", fill_price=Decimal("181.15"))
    assert buy.reserved == Decimal("0.47")  # ceil(0.452875)=0.46 + tick
    assert sell.reserved == Decimal("0.49")  # 0.46 + 0.02 + tick
    eight_buy = reserve_leg_cost(side="buy", fill_price=Decimal("181.15"), quantity=8)
    eight_sell = reserve_leg_cost(side="sell", fill_price=Decimal("181.15"), quantity=8)
    # notional 1,449.20: ceil(3.623)=3.63 commission + 8 ticks.
    assert eight_buy.reserved == Decimal("3.63") + Decimal("0.08")
    # sell adds ceil(0.14492)=0.15 regulatory fee.
    assert eight_sell.reserved == Decimal("3.63") + Decimal("0.15") + Decimal("0.08")
    reported = reserve_leg_cost(
        side="buy", fill_price=Decimal("181.15"), broker_fee=Decimal("0.90")
    )
    assert reported.loss_gate_cost == Decimal("0.90")


def test_limits_are_locked(monkeypatch):
    assert_limits_locked()
    # hk 8217 stage-1 values (decision/2026-12-03/at-live-pilot-caps-stage1).
    assert ORDER_NOTIONAL_USD == Decimal("1500")
    assert PRICE_CAP_USD == Decimal("1500")
    assert DAILY_ORDER_LIMIT == 20
    assert DAILY_LOSS_LIMIT_USD == Decimal("200")
    monkeypatch.setattr(limits, "DAILY_ORDER_LIMIT", 11)
    with pytest.raises(RuntimeError):
        limits.assert_limits_locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", limits.SYMBOLS)
async def test_claim_accepts_every_locked_symbol(symbol):
    journal, _ = memory_journal()
    exchange = "NYSE" if symbol == "SPLG" else "NASD"
    await journal.claim("b1", NOW, BUY | {"symbol": symbol, "exchange": exchange})


@pytest.mark.asyncio
async def test_claim_accepts_price_at_expanded_cap():
    journal, _ = memory_journal()
    # A share at the 1,500 USD cap is still one whole share.
    await journal.claim("b1", NOW, BUY | {"price": "1500"})
    assert order_quantity(Decimal("1500")) == 1


def _calendar(start: datetime, end: datetime) -> TossMarketCalendar:
    day = TossUsMarketDay(
        date=date(2026, 11, 30),
        day_market=TossSessionWindow(start=start, end=end),
        pre_market=None,
        regular_market=None,
        after_market=None,
    )
    return TossMarketCalendar(market="us", days=(day,))


def test_window_is_the_toss_day_market_inside_the_hard_bound():
    calendar = _calendar(
        datetime(2026, 11, 30, 9, 0, tzinfo=KST),
        datetime(2026, 11, 30, 18, 0, tzinfo=KST),
    )
    window = window_for(calendar, date(2026, 11, 30))
    assert window.opens == datetime(2026, 11, 30, 10, 0, tzinfo=KST)
    assert window.closes == datetime(2026, 11, 30, 17, 30, tzinfo=KST)
    assert window.new_order_cutoff == datetime(2026, 11, 30, 17, 15, tzinfo=KST)
    assert window.cancel_cutoff == datetime(2026, 11, 30, 17, 25, tzinfo=KST)
    narrow = window_for(
        _calendar(
            datetime(2026, 11, 30, 11, 0, tzinfo=KST),
            datetime(2026, 11, 30, 16, 0, tzinfo=KST),
        ),
        date(2026, 11, 30),
    )
    assert (narrow.opens.hour, narrow.closes.hour) == (11, 16)


def test_no_window_without_calendar_or_on_a_closed_day():
    assert window_for(None, date(2026, 11, 30)) is None
    calendar = _calendar(
        datetime(2026, 11, 30, 18, 0, tzinfo=KST),
        datetime(2026, 11, 30, 20, 0, tzinfo=KST),
    )
    assert window_for(calendar, date(2026, 11, 30)) is None


async def _filled_buy(journal, signal: str, symbol: str, price: str) -> None:
    await journal.claim(signal, NOW, BUY | {"symbol": symbol, "price": price})
    await journal.append(signal, "ack", NOW, {"order_no": f"o-{signal}"})
    await journal.append(signal, "filled", NOW, {"fill_price": price})


@pytest.fixture
def multi_on(monkeypatch):
    from app.services.kis_us_daymarket_pilot.journal import MULTI_POSITION_GATE

    monkeypatch.setenv(MULTI_POSITION_GATE, "true")


@pytest.mark.asyncio
async def test_one_open_position_per_symbol_and_sells_match_by_symbol(multi_on):
    """hk 7561: a carried NVDA share does not refuse another symbol's entry."""
    journal, _ = memory_journal()
    await _filled_buy(journal, "b1", "NVDA", "181.15")
    await _filled_buy(journal, "b2", "QQQ", "500")
    snapshot = await journal.snapshot(NOW)
    assert [p.symbol for p in snapshot.open_positions] == ["NVDA", "QQQ"]
    with pytest.raises(PilotJournalBlocked, match="open filled") as exc:
        await journal.claim("s1", NOW, _sell("b1", "181.15", "182") | {"symbol": "QQQ"})
    assert exc.value.code == "exit_mismatch"
    await journal.claim("s2", NOW, _sell("b2", "500", "501") | {"symbol": "QQQ"})


@pytest.mark.asyncio
async def test_each_open_position_reserves_an_exit_slot(multi_on):
    journal, _ = memory_journal()
    await _filled_buy(journal, "b1", "NVDA", "100")
    for n in range(DAILY_ORDER_LIMIT - 4):
        await journal.claim(f"r{n}", NOW, BUY | {"symbol": "AAPL", "price": "100"})
        await journal.append(f"r{n}", "rejected", NOW, {})
    # 1 + 16 rejected orders + QQQ buy + QQQ exit + NVDA exit = 20.
    await journal.claim("q1", NOW, BUY | {"symbol": "QQQ", "price": "100"})
    await journal.append("q1", "rejected", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="exit slot") as exc:
        await journal.claim("q2", NOW, BUY | {"symbol": "QQQ", "price": "100"})
    assert exc.value.code == "exit_slot_reserved"
    # The exit itself is never refused for a reserved slot.
    await journal.claim("s1", NOW, _sell("b1", "100", "101"))


@pytest.mark.asyncio
async def test_two_open_entries_in_one_symbol_stop_the_journal():
    journal, storage = memory_journal()
    await _filled_buy(journal, "b1", "NVDA", "100")
    # A second NVDA entry can only appear if the journal and account diverged.
    from app.services.kis_us_daymarket_pilot.journal import PilotEvent

    storage.rows.extend(
        [
            PilotEvent("b2", "claim", NOW, BUY | {"price": "100"}),
            PilotEvent("b2", "ack", NOW, {"order_no": "x"}),
            PilotEvent("b2", "filled", NOW, {"fill_price": "100"}),
        ]
    )
    with pytest.raises(PilotJournalBlocked, match="investigation") as exc:
        await journal.snapshot(NOW)
    assert exc.value.code == "position_investigation"


@pytest.mark.asyncio
async def test_entry_block_is_a_record_not_an_order():
    journal, storage = memory_journal()
    await journal.record_entry_block(
        "p6-20261130-QQQ-entry", NOW, {"symbol": "QQQ", "reason": "insufficient_usd"}
    )
    await journal.record_entry_block(
        "p6-20261130-QQQ-entry", NOW, {"symbol": "QQQ", "reason": "insufficient_usd"}
    )
    snapshot = await journal.snapshot(NOW)
    assert snapshot.orders_today == 0 and snapshot.pending == ()
    assert storage.rows == []
    assert [b.reason for b in storage.entry_blocks] == ["insufficient_usd"] * 2
    await journal.claim("b1", NOW, BUY)
    with pytest.raises(ValueError):
        await journal.record_entry_block("x", NOW, {"symbol": "QQQ"})


@pytest.mark.asyncio
async def test_a_retried_exit_cannot_spend_another_positions_slot(multi_on):
    """F r4738814404/r4738814617: NVDA and QQQ open with two orders used.
    NVDA's retries may not take the last order, which QQQ's exit still needs."""
    journal, _ = memory_journal()
    await _filled_buy(journal, "b1", "NVDA", "100")
    await _filled_buy(journal, "b2", "QQQ", "100")
    for n in range(DAILY_ORDER_LIMIT - 6):
        await journal.claim(f"r{n}", NOW, BUY | {"symbol": "AAPL", "price": "100"})
        await journal.append(f"r{n}", "rejected", NOW, {})
    assert (await journal.snapshot(NOW)).orders_today == DAILY_ORDER_LIMIT - 4
    for n in range(2):
        await journal.claim(f"s{n}", NOW, _sell("b1", "100", "101"))
        await journal.append(f"s{n}", "rejected", NOW, {})
    assert (await journal.snapshot(NOW)).orders_today == DAILY_ORDER_LIMIT - 2
    # The next NVDA exit still leaves the final order for QQQ.
    await journal.claim("s2", NOW, _sell("b1", "100", "101"))
    await journal.append("s2", "rejected", NOW, {})
    with pytest.raises(PilotJournalBlocked, match="other open position") as exc:
        await journal.claim("s3", NOW, _sell("b1", "100", "101"))
    assert exc.value.code == "exit_slot_reserved"
    # QQQ's first exit still has order 10.
    qqq_sell = _sell("b2", "100", "101") | {"symbol": "QQQ"}
    await journal.claim("q-exit", NOW, qqq_sell)


@pytest.mark.asyncio
async def test_identical_terminal_evidence_is_recorded_once():
    """F r4738814603: two runs observing one fill do not error."""
    journal, storage = memory_journal()
    await journal.claim("b1", NOW, BUY)
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    evidence = {"fill_price": "181.15", "filled_qty": 8}
    await journal.append("b1", "filled", NOW, evidence)
    await journal.append("b1", "filled", NOW, dict(evidence))
    assert [e.kind for e in storage.rows].count("filled") == 1
    # Contradicting evidence is still refused.
    with pytest.raises(PilotJournalBlocked, match="terminal"):
        await journal.append(
            "b1", "filled", NOW, {"fill_price": "181.10", "filled_qty": 8}
        )
    with pytest.raises(PilotJournalBlocked, match="terminal"):
        await journal.append("b1", "cancelled", NOW, {})


@pytest.mark.asyncio
async def test_second_symbol_entry_needs_the_multi_position_gate(monkeypatch):
    from app.services.kis_us_daymarket_pilot.journal import MULTI_POSITION_GATE

    monkeypatch.delenv(MULTI_POSITION_GATE, raising=False)
    journal, _ = memory_journal()
    await _filled_buy(journal, "b1", "NVDA", "100")
    with pytest.raises(PilotJournalBlocked) as exc:
        await journal.claim("b2", NOW, BUY | {"symbol": "QQQ", "price": "100"})
    assert exc.value.code == "other_symbol_position_open"
    monkeypatch.setenv(MULTI_POSITION_GATE, "TRUE")
    with pytest.raises(PilotJournalBlocked):
        await journal.claim("b2", NOW, BUY | {"symbol": "QQQ", "price": "100"})


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        ("1500", 1),  # at the per-share cap: still one share
        ("1499.99", 1),
        ("750", 2),
        ("181.15", 8),
        ("150", 10),
        ("100", 15),
        ("0.5", 3000),
    ],
)
def test_order_quantity_is_the_whole_shares_inside_the_notional(price, expected):
    quantity = order_quantity(Decimal(price))
    assert quantity == expected
    assert quantity * Decimal(price) <= ORDER_NOTIONAL_USD


@pytest.mark.parametrize("price", ["0", "-1", "1500.01", "NaN"])
def test_order_quantity_refuses_prices_outside_the_cap(price):
    with pytest.raises(ValueError):
        order_quantity(Decimal(price))


def test_cost_reservation_and_projection_scale_with_quantity():
    one = reserve_leg_cost(side="buy", fill_price=Decimal("100"), quantity=1)
    fifteen = reserve_leg_cost(side="buy", fill_price=Decimal("100"), quantity=15)
    # commission ceil(1,500 x 0.0025)=3.75 and 15 ticks, vs 1 share's 0.25+0.01.
    assert one.reserved == Decimal("0.26")
    assert fifteen.reserved == Decimal("3.75") + Decimal("0.15")
    assert worst_case_round_trip_loss(Decimal("100"), 15) > worst_case_round_trip_loss(
        Decimal("100"), 1
    )
    with pytest.raises(ValueError, match="positive whole share"):
        reserve_leg_cost(side="buy", fill_price=Decimal("100"), quantity=0)


@pytest.mark.asyncio
async def test_exit_sells_exactly_the_journaled_entry_quantity():
    """hk 8217: an add-on entry owns only its proven quantity."""
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY | {"price": "100", "account_held_before": "50"})
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    await journal.append("b1", "filled", NOW, {"fill_price": "100", "filled_qty": 15})
    position = (await journal.snapshot(NOW)).position_for("NVDA")
    assert position.quantity == 15
    # Neither the account's whole holding (65) nor a different count is the pilot's.
    for quantity in (1, 14, 16, 65):
        with pytest.raises(PilotJournalBlocked, match="open filled") as exc:
            await journal.claim(
                f"s{quantity}",
                NOW,
                _sell("b1", "100", "101") | {"quantity": quantity},
            )
        assert exc.value.code == "exit_mismatch"
    await journal.claim("s1", NOW, _sell("b1", "100", "101"))


@pytest.mark.asyncio
async def test_fill_quantity_must_equal_the_claimed_quantity():
    journal, _ = memory_journal()
    await journal.claim("b1", NOW, BUY)
    await journal.append("b1", "ack", NOW, {"order_no": "1"})
    with pytest.raises(ValueError, match="claimed quantity"):
        await journal.append(
            "b1", "filled", NOW, {"fill_price": "181.15", "filled_qty": 1}
        )


@pytest.mark.asyncio
async def test_realized_pnl_scales_with_the_exit_quantity():
    journal, _ = memory_journal()
    await _round_trip(journal, 1, "100", "104", NOW)
    snapshot = await journal.snapshot(NOW)
    assert snapshot.gross_realized_today == Decimal("60")  # (104 - 100) x 15

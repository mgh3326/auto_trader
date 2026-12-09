"""Option scoring on synthetic bars (hk 8591). Prices are round numbers on purpose."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from research.btc_1205_replay import options as O
from research.btc_1205_replay.fetch import Bar

KST = timezone(timedelta(hours=9))


def bar(open_kst: datetime, o: str, h: str, low: str, c: str, minutes: int = 1) -> Bar:
    return Bar(
        open_utc=open_kst.astimezone(UTC),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(low),
        close=Decimal(c),
        volume=Decimal(1),
        quote_volume=Decimal(1),
        last_tick_stored_ms=None,
    )


def flat_1m(start: datetime, hours: int, px: str) -> list[Bar]:
    return [
        bar(start + timedelta(minutes=i), px, px, px, px) for i in range(hours * 60)
    ]


def test_floor_tick_uses_the_krw_grid() -> None:
    assert O.floor_tick(Decimal("58894999")) == Decimal("58894000")
    assert O.floor_tick(Decimal("58895000")) == Decimal("58895000")


def test_atr_is_the_mean_true_range_of_the_last_fourteen_bars() -> None:
    start = datetime(2026, 12, 5, 12, 0, tzinfo=KST)
    bars = [
        bar(start + timedelta(minutes=15 * i), "100", "110", "90", "100")
        for i in range(15)
    ]
    assert O.atr(bars) == Decimal(20)  # high-low = 20 each, no gaps
    with pytest.raises(ValueError):
        O.atr(bars[:14])


def test_ladder_levels_step_down_by_atr_from_the_lowest_confirmed_low() -> None:
    start = datetime(2026, 12, 5, 12, 0, tzinfo=KST)
    b15 = [
        bar(
            start + timedelta(minutes=15 * i),
            "60000000",
            "60500000",
            "59500000",
            "60000000",
        )
        for i in range(31)  # 12:00 .. 19:30 bars; the 19:45 bar is not confirmed at T0
    ]
    b15[10] = bar(
        start + timedelta(minutes=150), "60000000", "60500000", "58895000", "60000000"
    )
    levels = O.ladder_levels(b15)
    assert levels[0] == Decimal("58895000")
    atr = O.atr(O.confirmed_before(b15, 15, O.T0))
    assert levels[1] == O.floor_tick(Decimal("58895000") - atr)
    assert levels[2] == O.floor_tick(Decimal("58895000") - 2 * atr)


def test_scan_limit_separates_a_through_from_a_touch_and_ignores_bars_before_the_order() -> (
    None
):
    start = O.T0
    bars = [
        bar(
            start - timedelta(minutes=1), "100", "100", "50", "100"
        ),  # before T0: ignored
        bar(start, "100", "100", "90", "100"),
        bar(start + timedelta(minutes=1), "100", "100", "80", "100"),
    ]
    through = O.Tranche("t", Decimal(1), "limit", level=Decimal("85"))
    O.scan_limit(bars, through, O.T0, O.T0 + O.LIFE)
    assert through.reach == "through" and through.reach_at == bars[2].open_utc
    touch = O.Tranche("t", Decimal(1), "limit", level=Decimal("80"))
    O.scan_limit(bars, touch, O.T0, O.T0 + O.LIFE)
    assert touch.reach == "touch" and touch.reach_at == bars[2].open_utc
    assert touch.through_at is None and touch.touch_at == bars[2].open_utc
    both = O.Tranche("t", Decimal(1), "limit", level=Decimal("90"))
    O.scan_limit(bars, both, O.T0, O.T0 + O.LIFE)  # touched first, crossed later
    assert both.touch_at == bars[1].open_utc and both.through_at == bars[2].open_utc
    assert both.reach == "through"
    miss = O.Tranche("t", Decimal(1), "limit", level=Decimal("70"))
    O.scan_limit(bars, miss, O.T0, O.T0 + O.LIFE)
    assert miss.reach == "not_reached"


def test_recovery_needs_a_close_above_the_previous_bar_high_and_retest_holds_above_its_open() -> (
    None
):
    t0 = O.T0
    b15 = [
        bar(t0 + timedelta(minutes=15 * 0), "100", "105", "95", "98"),
        bar(
            t0 + timedelta(minutes=15 * 1), "98", "104", "94", "96"
        ),  # close 96 < prev high 105
        bar(
            t0 + timedelta(minutes=15 * 2), "96", "112", "95", "110"
        ),  # close 110 > prev high 104
        bar(
            t0 + timedelta(minutes=15 * 3), "110", "113", "97", "108"
        ),  # retest: low 97 >= open 96
        bar(t0 + timedelta(minutes=15 * 4), "108", "109", "100", "101"),
    ]
    rr = O.recovery_and_retest(b15, t0)
    assert rr["recovery_close"] == Decimal(110)
    assert rr["recovery_confirmed_at"] == (t0 + timedelta(minutes=45)).astimezone(UTC)
    assert rr["retest_held"] is True and rr["retest_close"] == Decimal(108)
    b15[3] = bar(t0 + timedelta(minutes=45), "110", "113", "90", "108")  # low 90 < 96
    assert O.recovery_and_retest(b15, t0)["retest_held"] is False


def test_taker_option_pnl_is_hand_computable() -> None:
    # price 100 -> 110 after one hour; fee 0.05%/side, 1 bp slippage on each taker leg
    slip = Decimal("0.0001")
    start = O.T0
    bars = [
        bar(start + timedelta(minutes=i), "100", "100", "100", "100") for i in range(30)
    ] + [
        bar(start + timedelta(minutes=i), "110", "110", "110", "110")
        for i in range(30, 130)
    ]
    t = O.Tranche("x", O.BUDGET, "taker", decided_at=O.T0)
    O.set_taker(O.index(bars), t, slip)
    assert t.fill_px == Decimal("100") * (1 + slip)
    ev = O.evaluate("immediate", [t], bars, "reach_full", {}, slip, horizons_h=(1,))
    qty = O.BUDGET / t.fill_px
    exit_px = Decimal("110") * (1 - slip)
    want = qty * exit_px * (1 - O.FEE) - O.BUDGET * (1 + O.FEE)
    assert Decimal(ev["h1"]["pnl_krw"]) == want.quantize(Decimal(1))
    assert ev["fill_rate"] == 1.0


def test_readings_differ_only_for_a_touch_reach() -> None:
    bars = flat_1m(O.T0, 3, "100")
    through = O.Tranche(
        "a",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        touch_at=O.T0.astimezone(UTC),
        through_at=O.T0.astimezone(UTC),
        reach_at=O.T0.astimezone(UTC),
    )
    touch = O.Tranche(
        "b",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="touch",
        touch_at=O.T0.astimezone(UTC),
        reach_at=O.T0.astimezone(UTC),
    )
    conv = {"through": Decimal("0.9"), "touch": Decimal(0)}
    rates = {
        r: O.evaluate(
            "x", [through, touch], bars, r, conv, Decimal(0), horizons_h=(1,)
        )["fill_rate"]
        for r in O.READINGS
    }
    assert rates == {
        "reach_full": 1.0,
        "through_only": 0.5,
        "measured": pytest.approx(0.45),
    }


def test_cash_has_no_fills_and_a_missing_exit_bar_is_unknown_not_zero() -> None:
    bars = flat_1m(O.T0, 1, "100")  # only 60 minutes: no exit bar for +24h
    t = O.Tranche("x", O.BUDGET, "taker", decided_at=O.T0)
    O.set_taker(O.index(bars), t, Decimal(0))
    ev = O.evaluate(
        "immediate", [t], bars, "reach_full", {}, Decimal(0), horizons_h=(24,)
    )
    assert ev["h24"]["pnl_krw"] is None and ev["h24"]["note"].startswith("UNKNOWN")
    cash = O.evaluate("cash", [], bars, "reach_full", {}, Decimal(0))
    assert cash["fill_rate"] == 0 and cash["h1"]["pnl_krw"] == "0"


def test_cost_of_unfilled_has_no_negative_zero() -> None:
    ev = {"unfilled_budget": "0"}
    imm = {"h1": {"pnl_pct_of_filled": -0.0119}, "h24": {"pnl_pct_of_filled": 0.01}}
    assert O.cost_of_unfilled(ev, imm) == {"h1": "0", "h24": "0"}
    ev = {"unfilled_budget": "1000000"}
    assert O.cost_of_unfilled(ev, imm) == {"h1": "-11900", "h24": "10000"}


def test_a_tranche_bought_after_the_exit_is_not_sold_at_that_horizon() -> None:
    bars = flat_1m(O.T0, 3, "100")
    early = O.Tranche(
        "a",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        touch_at=O.T0.astimezone(UTC),
        through_at=O.T0.astimezone(UTC),
        reach_at=O.T0.astimezone(UTC),
    )
    late_at = (O.T0 + timedelta(minutes=90)).astimezone(UTC)  # after the 1h exit
    late = O.Tranche(
        "b",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        touch_at=late_at,
        through_at=late_at,
        reach_at=late_at,
    )
    ev = O.evaluate(
        "x", [early, late], bars, "reach_full", {}, Decimal(0), horizons_h=(1,)
    )
    assert ev["h1"]["held_notional"] == str(O.BUDGET / 2)
    assert ev["h1"]["pending_after_exit_notional"] == str(O.BUDGET / 2)
    # flat price: only the early half pays fees (0.05% buy + 0.05% sell on 500,000)
    assert Decimal(ev["h1"]["pnl_krw"]) == (
        O.BUDGET / 2 * (1 - O.FEE) - O.BUDGET / 2 * (1 + O.FEE)
    ).quantize(Decimal(1))


def test_a_later_strict_crossing_is_not_hidden_by_an_earlier_touch() -> None:
    bars = [
        bar(O.T0 + timedelta(minutes=i), *px)
        for i, px in enumerate(
            [("101", "101", "100", "100"), ("100", "100", "99", "99")]
        )
    ]
    tr = O.Tranche("x", O.BUDGET, "limit", level=Decimal(100))
    O.scan_limit(bars, tr, O.T0, O.T0 + timedelta(hours=1))
    assert tr.touch_at == bars[0].open_utc and tr.through_at == bars[1].open_utc
    assert tr.reach == "through" and tr.reach_at == bars[1].open_utc
    conv = {"through": Decimal(1), "touch": Decimal(0)}
    for reading, fills in (("reach_full", 1), ("through_only", 1), ("measured", 1)):
        ev = O.evaluate("x", [tr], bars, reading, conv, Decimal(0), horizons_h=(1,))
        assert ev["fill_rate"] == fills
    # timestamps differ by reading: optimistic at the touch, strict at the crossing
    assert O.limit_fill_at(tr, "reach_full") == bars[0].open_utc
    assert O.limit_fill_at(tr, "through_only") == bars[1].open_utc
    assert O.limit_fill_at(tr, "measured") == bars[1].open_utc


def test_a_limit_crossing_in_the_candle_that_opens_at_the_exit_is_still_pending() -> (
    None
):
    bars = flat_1m(O.T0, 3, "100")
    first = O.Tranche(
        "a",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        reach_at=O.T0.astimezone(UTC),
        touch_at=O.T0.astimezone(UTC),
        through_at=O.T0.astimezone(UTC),
    )
    # opens exactly at the 1h exit time: its crossing may come after the exit is priced
    edge_at = (O.T0 + timedelta(hours=1)).astimezone(UTC)
    edge = O.Tranche(
        "b",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        reach_at=edge_at,
        touch_at=edge_at,
        through_at=edge_at,
    )
    ev = O.evaluate(
        "x", [first, edge], bars, "reach_full", {}, Decimal(0), horizons_h=(1,)
    )
    assert ev["h1"]["held_notional"] == str(O.BUDGET / 2)
    assert ev["h1"]["pending_after_exit_notional"] == str(O.BUDGET / 2)
    # one minute earlier it had closed by the exit and counts
    before = (O.T0 + timedelta(minutes=59)).astimezone(UTC)
    ok = O.Tranche(
        "c",
        O.BUDGET / 2,
        "limit",
        level=Decimal("100"),
        reach="through",
        reach_at=before,
        touch_at=before,
        through_at=before,
    )
    ev = O.evaluate(
        "x", [first, ok], bars, "reach_full", {}, Decimal(0), horizons_h=(1,)
    )
    assert ev["h1"]["held_notional"] == str(O.BUDGET)

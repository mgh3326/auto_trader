from __future__ import annotations

import pytest

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.arms import simulate

from .helpers import (
    DECISION_SLOT,
    PRICE,
    decision_minute,
    event,
    make_panel,
    rebuild,
    set_minute,
    set_slot,
)

pytestmark = pytest.mark.unit


def _setup(levels=(990.0,), **kw):
    panel, arrs = make_panel()
    ev = event(levels, **kw)
    m0 = decision_minute(ev, panel)
    return panel, arrs, ev, m0


def test_a_touch_is_not_a_fill():
    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + 5, PRICE, PRICE, 990.0, PRICE)  # low == limit exactly
    run = simulate(rebuild(arrs), ev, "a")
    assert run.fills == []
    assert run.h24.n_filled == 0 and run.h24.net == 0.0


def test_a_trading_through_the_limit_fills_at_the_limit():
    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + 5, PRICE, PRICE, 989.9, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert [(f.minute, f.price, f.kind) for f in run.fills] == [
        (m0 + 5, 990.0, "limit")
    ]


def test_no_fill_in_a_minute_before_the_decision_time():
    """A dip inside the signal slot itself (before its close) never fills."""

    panel, arrs, ev, m0 = _setup()
    set_minute(
        arrs, m0 - 1, PRICE, PRICE, 900.0, PRICE
    )  # last minute of the signal slot
    set_minute(arrs, m0 - 7, PRICE, PRICE, 900.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.fills == []
    # and the first eligible minute is the one that opens at the decision time
    set_minute(arrs, m0, PRICE, PRICE, 900.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert [f.minute for f in run.fills] == [m0]


def test_every_fill_is_in_a_bar_that_opens_at_or_after_the_decision_time():
    panel, arrs, ev, m0 = _setup((990.0, 980.0, 970.0))
    for k, low in enumerate((989.0, 979.0, 969.0)):
        set_minute(arrs, m0 + 3 + 40 * k, PRICE, PRICE, low, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert len(run.fills) == 3
    assert all(f.minute >= m0 for f in run.fills)


def test_mark_bar_is_reserved_no_fill_in_the_last_minute_of_a_horizon():
    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + C.H24_MINUTES - 1, PRICE, PRICE, 800.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.fills == []  # reserved as the mark bar
    set_minute(arrs, m0 + C.H24_MINUTES - 1, PRICE, PRICE, PRICE, PRICE)
    set_minute(arrs, m0 + C.H24_MINUTES - 2, PRICE, PRICE, 800.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert len(run.fills) == 1
    # the 1 h snapshot ignores fills in or after its own mark bar
    set_minute(arrs, m0 + C.H24_MINUTES - 2, PRICE, PRICE, PRICE, PRICE)
    set_minute(arrs, m0 + 58, PRICE, PRICE, 800.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.h1.n_filled == 1
    set_minute(arrs, m0 + 58, PRICE, PRICE, PRICE, PRICE)
    set_minute(arrs, m0 + 59, PRICE, PRICE, 800.0, PRICE)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.h1.n_filled == 0 and run.h24.n_filled == 1


def test_cash_arm_is_flat_zero():
    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + 5, PRICE, PRICE, 500.0, 500.0)
    run = simulate(rebuild(arrs), ev, "c")
    assert run.h1.net == run.h24.net == 0.0 and run.fills == [] and run.worst_dd is None


def test_a_fee_and_mark_arithmetic():
    """Fill at 990 with a flat price afterwards: net = liquidation value - cost."""

    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + 5, PRICE, PRICE, 989.0, 990.0)
    for m in range(m0 + 6, m0 + C.H24_MINUTES):
        set_minute(arrs, m, 990.0, 990.0, 990.0, 990.0)
    run = simulate(rebuild(arrs), ev, "a")
    cost = 1.0  # budget normalised: the single tranche costs weight x budget incl. fee
    qty = 1.0 / (990.0 * (1 + C.FEE))
    proceeds = qty * 990.0 * (1 - C.SLIP_TAKER) * (1 - C.FEE)
    assert run.h24.deployed == pytest.approx(cost)
    assert run.h24.net == pytest.approx(proceeds - cost)


def test_stop_cancels_resting_orders_and_exits_after_the_signal_slot():
    panel, arrs, ev, m0 = _setup((990.0, 800.0), stop_below=900.0)
    set_minute(arrs, m0 + 2, PRICE, PRICE, 989.0, 989.5)  # tranche 0 fills (slot 11)
    # slot 12 closes below the stop (low 880 stays above the 800 limit)
    set_slot(arrs, DECISION_SLOT + 2, 989.5, 989.5, 880.0, 890.0)
    # slot 13: would fill tranche 1 if the order were still live
    set_minute(arrs, m0 + 35, 890.0, 890.0, 700.0, 700.0)
    run = simulate(rebuild(arrs), ev, "a")
    assert [f.tranche for f in run.fills] == [0]
    assert run.stop_signal_slot == DECISION_SLOT + 2
    # the exit executes in the first minute of the slot after the signal slot,
    # never inside the signal slot itself
    assert run.stop_minute == m0 + 30
    # a fill and the stop exit never share a 1-minute bar
    assert all(f.minute < run.stop_minute for f in run.fills)


def test_b_recovery_close_releases_tranche_one_at_the_next_open_with_slippage():
    panel, arrs, ev, m0 = _setup((990.0, 980.0), stop_below=500.0)
    # slot 11: a drop to 960; slot 12: green close above the prior high and
    # >= 3 ATR (ab=1) above the trough 960 -> release at slot 13's first open
    set_slot(arrs, DECISION_SLOT + 1, 1000.0, 1000.0, 960.0, 962.0)
    set_slot(arrs, DECISION_SLOT + 2, 962.0, 1002.0, 961.0, 1001.0)
    set_slot(arrs, DECISION_SLOT + 3, 1001.0, 1003.0, 1000.0, 1002.0)
    run = simulate(rebuild(arrs), ev, "b")
    assert run.release_slots[0] == DECISION_SLOT + 2
    first = run.fills[0]
    assert first.tranche == 0 and first.kind == "market"
    assert first.minute == m0 + 30  # first minute of slot DECISION_SLOT + 3
    assert first.price == pytest.approx(1001.0 * (1 + C.SLIP_TAKER))


def test_b_never_buys_without_a_recovery_close():
    panel, arrs, ev, m0 = _setup((990.0, 980.0), stop_below=500.0)
    set_slot(
        arrs, DECISION_SLOT + 1, 1000.0, 1000.0, 900.0, 905.0
    )  # falling, no green close
    for s in range(DECISION_SLOT + 2, DECISION_SLOT + 20):
        set_slot(arrs, s, 905.0, 905.0, 880.0, 880.0)
    run = simulate(rebuild(arrs), ev, "b")
    assert run.fills == [] and run.h24.net == 0.0


def test_d_small_resting_first_tranche_then_recovery_for_the_rest():
    panel, arrs, ev, m0 = _setup((990.0, 980.0), stop_below=500.0)
    set_minute(arrs, m0 + 2, PRICE, PRICE, 989.0, 989.0)  # tranche 0 rests and fills
    set_slot(arrs, DECISION_SLOT + 1, 989.0, 989.0, 960.0, 962.0)
    set_slot(arrs, DECISION_SLOT + 2, 962.0, 1002.0, 961.0, 1001.0)
    set_slot(arrs, DECISION_SLOT + 3, 1001.0, 1003.0, 1000.0, 1002.0)
    run = simulate(rebuild(arrs), ev, "d")
    kinds = [(f.tranche, f.kind) for f in run.fills]
    assert (0, "limit") in kinds and (1, "market") in kinds


def test_b_halts_further_tranches_after_a_close_below_the_recovery_trough():
    panel, arrs, ev, m0 = _setup((990.0, 980.0, 970.0), stop_below=500.0)
    set_slot(arrs, DECISION_SLOT + 1, 1000.0, 1000.0, 960.0, 962.0)
    set_slot(
        arrs, DECISION_SLOT + 2, 962.0, 1002.0, 961.0, 1001.0
    )  # recovery -> tranche 0
    set_slot(
        arrs, DECISION_SLOT + 3, 1001.0, 1001.0, 940.0, 945.0
    )  # closes below trough 960
    set_slot(
        arrs, DECISION_SLOT + 4, 945.0, 1010.0, 944.0, 1008.0
    )  # would be a pullback buy
    for s in range(DECISION_SLOT + 5, DECISION_SLOT + 12):
        set_slot(arrs, s, 1008.0, 1010.0, 1005.0, 1008.0)
    run = simulate(rebuild(arrs), ev, "b")
    assert run.halt_slot == DECISION_SLOT + 3
    assert [f.tranche for f in run.fills] == [0]


def test_worst_drawdown_is_measured_after_the_first_fill_only():
    panel, arrs, ev, m0 = _setup()
    set_minute(arrs, m0 + 5, PRICE, PRICE, 989.0, 990.0)
    set_minute(arrs, m0 + 50, 990.0, 990.0, 940.0, 990.0)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.worst_dd is not None
    qty = 1.0 / (990.0 * (1 + C.FEE))
    assert run.worst_dd == pytest.approx(qty * 940.0 - 1.0)


def test_missed_pnl_counts_only_unfilled_tranches():
    panel, arrs, ev, m0 = _setup((990.0, 980.0))
    set_minute(arrs, m0 + 5, PRICE, PRICE, 989.0, 990.0)  # tranche 0 only (weight 1/3)
    run = simulate(rebuild(arrs), ev, "a")
    assert run.h24.n_filled == 1
    # the unfilled tranche weighs 2/3; the mark ends flat, so only costs remain
    ref = (1 - C.SLIP_TAKER) * (1 - C.FEE) / (
        (1 + C.SLIP_TAKER) * (1 + C.FEE)
    ) - 1  # flat mark
    assert run.h24.missed == pytest.approx((2 / 3) * ref)


def test_a_crash_slot_that_fills_and_breaks_the_stop_exits_in_a_later_bar():
    """The same slot crosses the limit and closes below the stop: fill, then exit later."""

    panel, arrs, ev, m0 = _setup((990.0,), stop_below=900.0)
    set_slot(arrs, DECISION_SLOT + 1, 1000.0, 1000.0, 850.0, 860.0)
    set_slot(arrs, DECISION_SLOT + 2, 860.0, 860.0, 840.0, 850.0)
    run = simulate(rebuild(arrs), ev, "a")
    assert len(run.fills) == 1
    assert run.stop_minute is not None and run.stop_minute > run.fills[0].minute
    assert run.stop_minute >= m0 + 15  # not before the signal slot has closed


@pytest.mark.parametrize("horizon", [C.H1_MINUTES, C.H24_MINUTES])
def test_marks_use_the_last_traded_close_before_the_reserved_minute(horizon):
    _, arrs, ev, m0 = _setup((990.0, 980.0))
    set_minute(arrs, m0 + 5, PRICE, PRICE, 989.0, PRICE)
    set_minute(arrs, m0 + horizon - 3, 1010, 1010, 1010, 1010)
    set_minute(arrs, m0 + horizon - 2, *([float("nan")] * 4))
    set_minute(arrs, m0 + horizon - 1, 1100, 1100, 1100, 1100)
    run = simulate(rebuild(arrs), ev, "a")
    snap = run.h1 if horizon == C.H1_MINUTES else run.h24
    fill = run.fills[0]
    assert snap.net == pytest.approx(
        fill.qty * 1010 * (1 - C.SLIP_TAKER) * (1 - C.FEE) - fill.cost
    )
    benchmark = (
        1010
        * (1 - C.SLIP_TAKER)
        * (1 - C.FEE)
        / (ev.p0 * (1 + C.SLIP_TAKER) * (1 + C.FEE))
    )
    assert snap.missed == pytest.approx((2 / 3) * (benchmark - 1))


@pytest.mark.parametrize("arm, tranche", [("b", 0), ("d", 1)])
def test_recovery_buys_at_first_traded_minute_across_empty_slots(arm, tranche):
    _, arrs, ev, m0 = _setup((990.0, 980.0), stop_below=500.0)
    set_slot(arrs, DECISION_SLOT + 1, 1000.0, 1000.0, 960.0, 962.0)
    set_slot(arrs, DECISION_SLOT + 2, 962.0, 1002.0, 961.0, 1001.0)
    first_trade = m0 + 2 * 15 + 2 * 15 + 3
    for values in arrs.values():
        values[m0 + 2 * 15 : first_trade] = float("nan")
    set_minute(arrs, first_trade, 1020, 1020, 1020, 1020)
    run = simulate(rebuild(arrs), ev, arm)
    market_fills = [fill for fill in run.fills if fill.kind == "market"]
    assert [(fill.tranche, fill.minute) for fill in market_fills] == [
        (tranche, first_trade)
    ]
    assert market_fills[0].price == pytest.approx(1020 * (1 + C.SLIP_TAKER))

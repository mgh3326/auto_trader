from __future__ import annotations

import math

import numpy as np
import pytest

from research.usdm_trend_baseline.constants import (
    HARD_STOP_FRACTION,
    TAKER_FEE,
    WARMUP_DAYS,
    W,
)
from research.usdm_trend_baseline.engine import KillSwitch, simulate

from .helpers import make_panel, rising_prices

ENTRY_DAY = WARMUP_DAYS + 1  # first day after the warm-up with a +1 signal


def test_kill_switch_latches_on_two_consecutive_hard_stops_in_one_day() -> None:
    switch = KillSwitch()
    switch.record_exit("hard_stop", 5)
    assert not switch.blocks_entries(5)
    switch.record_exit("hard_stop", 5)
    assert switch.blocks_entries(5)
    assert not switch.blocks_entries(6)


def test_kill_switch_is_reset_by_a_non_stop_exit_and_by_a_new_day() -> None:
    switch = KillSwitch()
    switch.record_exit("hard_stop", 5)
    switch.record_exit("signal_flip", 5)
    switch.record_exit("hard_stop", 5)
    assert not switch.blocks_entries(5)
    other_day = KillSwitch()
    other_day.record_exit("hard_stop", 4)
    other_day.record_exit("hard_stop", 5)
    assert not other_day.blocks_entries(5)


def test_kill_switch_refuses_any_other_stop_count() -> None:
    with pytest.raises(ValueError):
        KillSwitch(consecutive=3)


def _fees_from_events(result) -> float:
    return sum(
        abs(e.quantity_after - e.quantity_before) * e.price * TAKER_FEE
        for e in result.events
    )


def test_fee_and_turnover_are_exactly_the_traded_notional() -> None:
    panel = make_panel(rising_prices(360))
    result = simulate(panel, "v3-trend-l60")
    assert result.fee[-1] == pytest.approx(_fees_from_events(result), rel=1e-12)
    notional = sum(
        abs(e.quantity_after - e.quantity_before) * e.price for e in result.events
    )
    assert result.traded_notional[-1] == pytest.approx(notional, rel=1e-12)


def test_trend_enters_at_the_sized_quantity_on_the_first_positive_tick() -> None:
    panel = make_panel(rising_prices(320))
    result = simulate(panel, "v3-trend-l60")
    first = next(e for e in result.events if e.action == "open")
    assert first.day == ENTRY_DAY
    assert first.hour_index == ENTRY_DAY * 24
    assert first.quantity_after == pytest.approx(
        W * first.price**-1 * 1.0, rel=1e-9
    ) or (first.quantity_after == pytest.approx(W / first.price, rel=1e-9))


def test_hard_stop_fills_at_the_stop_price_on_a_dipping_bar() -> None:
    prices = rising_prices(320)
    crash_hour = 260 * 24 + 5
    entry_price = float(prices[ENTRY_DAY])
    panel = make_panel(prices, lows={crash_hour: 0.85 * float(prices[260])})
    result = simulate(panel, "v3-trend-l60")
    stop = [e for e in result.events if e.reason == "hard_stop"]
    assert len(stop) == 1
    assert stop[0].action == "close"
    assert stop[0].quantity_after == 0.0
    assert stop[0].price == pytest.approx(entry_price * (1.0 - HARD_STOP_FRACTION))


def test_time_exit_is_followed_by_a_same_hour_reentry_while_the_signal_holds() -> None:
    panel = make_panel(rising_prices(560))
    result = simulate(panel, "v3-trend-l60")
    exit_event = next(e for e in result.events if e.reason == "time_exit")
    assert exit_event.hour_index == ENTRY_DAY * 24 + 30 * 24
    reentry = [
        e
        for e in result.events
        if e.hour_index == exit_event.hour_index and e.action == "open"
    ]
    assert reentry, "the signal still holds, so the lane re-enters at the same tick"


def test_funding_is_paid_by_longs_on_a_positive_rate_and_matches_the_formula() -> None:
    prices = rising_prices(320)
    panel = make_panel(prices, funding=0.0001)
    result = simulate(panel, "v3-trend-l60")
    series = panel.series["BTCUSDT"]
    # quantity held at the start of each hour: events earlier than that hour
    events = sorted(result.events, key=lambda e: e.hour_index)
    expected = 0.0
    quantity = 0.0
    index = 0
    for hour in range(len(panel.hours_ms)):
        while index < len(events) and events[index].hour_index < hour:
            quantity = events[index].quantity_after
            index += 1
        expected += (
            -quantity * float(series.mark_open[hour]) * float(series.funding_rate[hour])
        )
    assert result.funding[-1] == pytest.approx(expected, rel=1e-9)
    assert result.funding[-1] < 0.0


def test_ewmac_variants_trade_a_capped_positive_exposure_on_a_rising_path() -> None:
    panel = make_panel(rising_prices(360))
    for variant in ("v1-ewmac-fixed", "v2-ewmac-voltarget"):
        result = simulate(panel, variant)
        # The end-of-day snapshot is marked at the close, so it can drift past
        # the decision-time cap by one day of price move (1%/day here).
        exposure = result.exposure["BTCUSDT"]
        assert 0.0 < exposure[-1] <= 2.0 * W * 1.02
        # Every decision-time target is capped at 2W of the equity at that open.
        # Equity never exceeds its maximum over the run, so the notional bought
        # never exceeds 2W of that maximum (plus the same drift allowance).
        ceiling = 2.0 * W * float(np.max(result.equity)) * 1.02
        for event in result.events:
            if event.action == "resize":
                assert abs(event.quantity_after) * event.price <= ceiling + 1e-9
        assert result.unverified_decisions >= 0


def test_warmup_days_hold_no_position() -> None:
    panel = make_panel(rising_prices(320))
    result = simulate(panel, "v1-ewmac-fixed")
    assert np.all(result.traded_notional[:WARMUP_DAYS] == 0.0)
    assert all(math.isfinite(x) for x in result.equity)

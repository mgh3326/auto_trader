"""hk 8495: pure rules of the three add-on arms on synthetic one minute series."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.services.upbit_addon_arm_retro import rules

from ._series import BTC, at, bar, btc_series, plan, series, window

SOL = plan()
#: Bucket 0-14 closes at 78,800 (recovery); minute 20 trades back into the zone.
RECOVERED = {"m14": bar(14, 78800), "m20": bar(20, open_=78600, close=78200)}


def retest(bars, view, *, coin=SOL, btc_bars=None):
    return rules.recovery_retest(
        coin,
        bars,
        BTC,
        btc_series(range(0, 200)) if btc_bars is None else btc_bars,
        view,
    )


def test_price_touch_fills_at_the_upper_bound_plus_one_tick_without_recovery():
    bars = series(range(0, 60), m7=bar(7, open_=78600, close=78500, low=78400))
    view = window(60)

    touched = rules.price_touch(SOL, bars, view)

    assert touched.outcome == "virtual_fill"
    assert touched.signal_at == at(8)
    assert touched.fill.reference_price == Decimal("78400")
    assert touched.fill.price == Decimal("78450")  # 50 KRW tick
    # The same series never closes a 15 minute bar at the recovery line.
    waited = retest(series(range(0, 60), 78500, m7=bars[at(7)]), view)
    assert (waited.outcome, waited.reason) == ("signal_not_fired", "window_closed")
    assert waited.fill is None
    assert waited.return_1h == rules.Measure(None, "no_fill")


def test_price_touch_one_tick_above_the_zone_does_not_fill():
    result = rules.price_touch(SOL, series(range(0, 30), 78450), window(30))

    assert (result.outcome, result.reason) == ("signal_not_fired", "window_closed")


def test_price_touch_gapping_open_fills_at_the_open():
    result = rules.price_touch(SOL, series(range(0, 5), m0=bar(0, 78100)), window(5))

    assert result.fill.reference_price == Decimal("78100")


def test_retest_after_a_closed_recovery_fills():
    result = retest(series(range(0, 60), **RECOVERED), window(60))

    assert result.outcome == "virtual_fill"
    assert result.recovery_closed_at == at(15)
    assert result.signal_at == at(21)
    # Opened above the zone, came back into it: filled at the upper bound.
    assert result.fill.price == Decimal("78450")


def test_a_touch_before_the_recovery_is_not_a_retest():
    bars = series(range(0, 60), 78600, m3=bar(3, 78200), m14=bar(14, 78800))

    result = retest(bars, window(60))

    assert (result.outcome, result.reason) == ("signal_not_fired", "window_closed")
    assert result.recovery_closed_at == at(15)


def test_the_retest_must_start_after_the_recovery_was_known():
    # Minute 15 starts at the recovery close, before the 14th bar arrived.
    bars = series(range(0, 60), 78600, m14=bar(14, 78800), m15=bar(15, 78200))

    assert retest(bars, window(60)).outcome == "signal_not_fired"


def test_only_the_close_of_the_fifteen_minute_bar_recovers():
    bars = series(
        range(0, 60),
        78600,
        m5=bar(5, 78600, high=79500),
        m14=bar(14, 78690),
        m20=bar(20, 78200),
    )

    result = retest(bars, window(60))

    assert result.outcome == "signal_not_fired"
    assert result.recovery_closed_at is None


def test_an_incomplete_fifteen_minute_bar_never_counts():
    bars = series(range(0, 60), m9=None, **RECOVERED)

    assert rules.fifteen_minute_bar(bars, at(0), window(60)) is None
    result = retest(bars, window(60))
    assert (result.outcome, result.reason) == ("data_missing", "coin_minute_missing")
    assert result.event_minute == at(9)
    assert result.fill is None


def test_a_gap_before_the_decision_instant_makes_the_first_bucket_unknown():
    bars = series(range(0, 60), m2=None, **RECOVERED)

    result = retest(bars, window(60, decided=5, start=5))

    assert (result.outcome, result.reason) == ("data_missing", "coin_minute_missing")
    assert result.recovery_closed_at is None


def test_an_in_progress_fifteen_minute_bar_never_counts():
    bars = series(range(0, 15), m13=bar(13, 78900), m14=bar(14, 78900))
    view = window(14, evaluated=14)

    assert rules.fifteen_minute_bar(bars, at(0), view) is None
    result = retest(bars, view)
    assert result.outcome == "signal_not_fired"
    assert result.recovery_closed_at is None
    # The window may also simply end inside the bucket.
    assert rules.fifteen_minute_bar(bars, at(0), window(14)) is None


def test_the_fifteen_minute_bar_needs_utc_alignment():
    with pytest.raises(ValueError, match="aligned"):
        rules.fifteen_minute_bar({}, at(1), window(60))


def test_a_bar_received_after_its_decision_is_ignored():
    late = bar(7, 78200, receipt=timedelta(minutes=10))
    bars = series(range(0, 30), m7=late)

    touched = rules.price_touch(SOL, bars, window(30))

    assert (touched.outcome, touched.reason) == ("data_missing", "coin_minute_missing")
    assert touched.fill is None
    late_close = bar(14, 78800, receipt=timedelta(minutes=10))
    assert (
        rules.fifteen_minute_bar(
            series(range(0, 30), m14=late_close), at(0), window(30)
        )
        is None
    )


def test_a_minute_still_inside_its_receipt_lag_is_pending_not_missing():
    result = rules.price_touch(SOL, series(range(0, 9)), window(30, evaluated=11))

    assert (result.outcome, result.reason) == ("signal_not_fired", "window_open")


@pytest.mark.parametrize(
    ("cancel", "reason"),
    [
        (bar(18, 78500, low=73750), "new_day_low"),
        (bar(18, 78500, low=77750), "hold_off_line_broken"),
    ],
)
def test_a_new_low_cancels_the_coin_before_its_retest(cancel, reason):
    result = retest(series(range(0, 60), m18=cancel, **RECOVERED), window(60))

    assert (result.outcome, result.reason) == ("cancelled_new_low", reason)
    assert result.event_minute == at(18)
    assert result.fill is None


def test_a_cancel_in_the_retest_minute_wins():
    bars = series(range(0, 60), **RECOVERED | {"m20": bar(20, 78200, low=77700)})

    assert retest(bars, window(60)).outcome == "cancelled_new_low"


def test_a_low_equal_to_the_line_or_day_low_does_not_cancel():
    bars = series(range(0, 60), m18=bar(18, 78500, low=77800), **RECOVERED)

    assert retest(bars, window(60)).outcome == "virtual_fill"
    no_line = plan(hold_off_line=None)
    equal = series(range(0, 60), m18=bar(18, 78500, low=73800), **RECOVERED)
    assert retest(equal, window(60), coin=no_line).outcome == "virtual_fill"


def test_a_new_btc_day_low_cancels_the_alts():
    btc_bars = btc_series(range(0, 60), m17=bar(17, 59400000, low=59350000))
    bars = series(range(0, 60), **RECOVERED)

    result = retest(bars, window(60), btc_bars=btc_bars)

    assert (result.outcome, result.reason) == ("cancelled_new_low", "btc_new_day_low")
    own = rules.recovery_retest(BTC, btc_bars, BTC, btc_bars, window(60))
    assert (own.outcome, own.reason) == ("cancelled_new_low", "new_day_low")
    # Arm A ignores cancels.
    assert rules.price_touch(SOL, bars, window(60)).outcome == "virtual_fill"


def test_a_btc_new_low_after_the_fill_does_not_undo_it():
    btc_bars = btc_series(range(0, 60), m30=bar(30, 59000000))

    result = retest(series(range(0, 60), **RECOVERED), window(60), btc_bars=btc_bars)

    assert result.outcome == "virtual_fill"


def test_an_unknown_btc_minute_leaves_the_alt_unknown():
    result = retest(
        series(range(0, 60), **RECOVERED),
        window(60),
        btc_bars=btc_series(range(0, 60), m16=None),
    )

    assert (result.outcome, result.reason) == ("data_missing", "btc_minute_missing")


@pytest.mark.parametrize(
    ("bars", "btc_bars", "reason"),
    [
        (
            series(range(0, 60), 78500, m16=bar(16, 78500, low=73000)),
            btc_series(range(0, 60), m16=None),
            "new_day_low",
        ),
        (
            series(range(0, 60), 78500, m16=None),
            btc_series(range(0, 60), m16=bar(16, 59000000)),
            "btc_new_day_low",
        ),
    ],
)
def test_a_known_break_cancels_even_if_the_other_series_has_a_gap(
    bars, btc_bars, reason
):
    result = retest(bars, window(60), btc_bars=btc_bars)

    assert (result.outcome, result.reason) == ("cancelled_new_low", reason)


def test_a_minute_still_awaited_is_not_reported_as_a_gap():
    result = retest(
        series(range(0, 10), 78500, m9=None),
        window(60, evaluated=11),
        btc_bars=btc_series(range(0, 10)),
    )

    assert (result.outcome, result.reason) == ("signal_not_fired", "window_open")


def test_a_new_low_between_decision_and_window_start_cancels():
    bars = series(range(0, 60), 78500, m3=bar(3, 78500, low=73000))

    result = retest(bars, window(60, start=15))

    assert (result.outcome, result.event_minute) == ("cancelled_new_low", at(3))


def _filled_series(last: int, **overrides):
    return series(range(0, last), 79000, m0=bar(0, 78400), **overrides)


def test_returns_are_net_of_fee_and_a_tick_each_side():
    bars = _filled_series(1500, m60=bar(60, 80000), m1440=bar(1440, 77000))

    result = rules.price_touch(SOL, bars, window(5, evaluated=3000))

    buy = Decimal("78450") * Decimal("1.0005")
    for measure, close in ((result.return_1h, 80000), (result.return_24h, 77000)):
        net = Decimal(close - 50) * Decimal("0.9995") / buy - 1
        assert measure.reason is None
        assert measure.value == net.quantize(Decimal("0.00000001"))
        assert measure.pnl_krw == (Decimal("100000") * net).quantize(Decimal("0.01"))


def test_horizons_and_drawdown_are_open_until_their_bar_exists():
    bars = _filled_series(70)

    result = rules.price_touch(SOL, bars, window(5, evaluated=60))

    assert result.return_1h == rules.Measure(None, "window_open")
    assert result.return_24h == rules.Measure(None, "window_open")
    assert result.max_further_drawdown_24h == rules.Measure(None, "window_open")
    # Closed but still inside the receipt lag: not yet a gap.
    just_closed = rules.price_touch(SOL, _filled_series(60), window(5, evaluated=62))
    assert just_closed.return_1h.reason == "window_open"
    assert rules.price_touch(SOL, bars, window(5, evaluated=70)).return_1h.value


def test_a_missing_horizon_bar_is_data_missing_after_the_lag():
    bars = _filled_series(1500, m60=None)

    result = rules.price_touch(SOL, bars, window(5))

    assert result.return_1h == rules.Measure(None, "data_missing")
    assert result.return_24h.value is not None
    assert result.max_further_drawdown_24h == rules.Measure(None, "data_missing")


def test_a_horizon_bar_received_after_the_evaluation_is_not_read():
    bars = _filled_series(1500, m60=bar(60, 80000, receipt=timedelta(days=30)))

    assert rules.price_touch(SOL, bars, window(5)).return_1h.reason == "data_missing"


def test_max_further_drawdown_runs_from_the_fill_to_24h():
    bars = _filled_series(
        1500,
        m500=bar(500, 79000, low=70605),
        # Closes after fill + 24h: outside the window.
        m1441=bar(1441, 79000, low=1000),
    )

    result = rules.price_touch(SOL, bars, window(5))

    assert result.max_further_drawdown_24h.value == (
        Decimal("70605") / Decimal("78450") - 1
    ).quantize(Decimal("0.00000001"))


def test_drawdown_includes_the_filling_bar():
    bars = series(range(0, 1500), 79000, m0=bar(0, open_=79000, close=79000, low=76000))

    result = rules.price_touch(SOL, bars, window(5))

    assert result.max_further_drawdown_24h.value == (
        Decimal("76000") / Decimal("78450") - 1
    ).quantize(Decimal("0.00000001"))


def test_cash_never_buys():
    result = rules.cash()

    assert (result.outcome, result.fill) == ("signal_not_fired", None)
    assert result.return_24h == rules.Measure(None, "no_fill")

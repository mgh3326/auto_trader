from __future__ import annotations

import numpy as np
import pytest

from research.entry_confirm import config as C
from research.entry_confirm.entries import evaluate_signal

from .helpers import CONF, FAR, bars, down_leg, mirrored, up_leg

pytestmark = pytest.mark.unit

LEVEL = 115.0  # ratio 0.5 of the 100 -> 130 up-leg
FEE = C.FEE_PER_SIDE


def _eval(over, *, default=FAR, ratio=0.5, leg=None, fee=FEE):
    leg = leg or up_leg()
    return evaluate_signal(bars(over, default=default), leg, ratio, fee=fee)


def _r(entry, exit_price, risk, fee=FEE):
    return (exit_price - entry - fee * (abs(entry) + abs(exit_price))) / risk


def test_touch_fill_and_stop_on_the_fill_bar():
    # touches 115 and trades through the 114 stop in the same bar; closes through
    row, why = _eval({33: (117.0, 118.0, 113.5, 114.0)})
    assert why == "touched"
    assert row["Tc_fill"] == row["To_fill"] == 1.0
    assert row["Tc1_R"] == pytest.approx(_r(115.0, 114.0, 1.0))
    assert row["Tc1_exit"] == "stop" and row["Tc1_mae"] == 1.0
    assert row["Tc1_win"] == 0.0
    # K: the touch bar closed through the level, so K never enters
    assert row["K_fill"] == 0.0 and row["k_status"] == "close_through"
    assert row["K1_R"] == 0.0


def test_the_touch_bar_must_reach_the_level_exactly():
    row, _ = _eval({33: (117.0, 118.0, 115.0, 117.0)})  # low == level touches
    assert row["Tc_fill"] == 1.0
    row, why = _eval({33: (117.0, 118.0, 115.01, 117.0)})  # one hair above: no touch
    assert why == "no_touch" and row["Tc_fill"] == 0.0 and row["K_fill"] == 0.0


def test_fill_bar_target_separates_the_two_t_models():
    hold = (115.7, 115.9, 115.5, 115.6)  # inside (stop, 1R target): nothing happens
    row, _ = _eval({33: (117.0, 118.0, 114.9, 117.5)}, default=hold)
    # optimistic T lets the 116 target hit on the fill bar; conservative T cannot
    assert row["To1_exit"] == "target"
    assert row["To1_R"] == pytest.approx(_r(115.0, 116.0, 1.0))
    assert row["Tc1_exit"] == "time"
    expiry_close = 115.6
    assert row["Tc1_R"] == pytest.approx(_r(115.0, expiry_close, 1.0))


def test_a_bar_that_reaches_stop_and_target_counts_as_the_stop():
    row, _ = _eval({33: (117.0, 117.0, 115.5, 116.0), 34: (116.0, 130.0, 100.0, 116.0)})
    assert row["To1_exit"] == "stop" and row["Tc2_exit"] == "stop"


def test_confirm_entry_at_the_next_open_with_the_stop_beyond_the_touch_bar():
    over = {
        33: (117.0, 118.0, 114.5, 116.0),  # touches, closes back above 115: confirmed
        34: (116.2, 118.5, 116.0, 118.0),  # the entry bar: opens 116.2
    }
    row, _ = _eval(over)
    assert row["k_status"] == "filled" and row["K_fill"] == 1.0
    stop = 114.5 - C.K_STOP_PAD_ATR * 1.0  # touch bar low - 0.1 ATR
    risk = 116.2 - stop
    assert row["K_risk"] == pytest.approx(risk / 1.0)
    # 1R target = 116.2 + risk = 118.0 is reached inside the entry bar
    assert row["K1_exit"] == "target"
    assert row["K1_R"] == pytest.approx(_r(116.2, 116.2 + risk, risk))
    # 2R is reached on the next (far) bar
    assert row["K2_exit"] == "target"
    assert row["K2_R"] == pytest.approx(_r(116.2, 116.2 + 2 * risk, risk))
    # T on the same signal filled at the level with risk 1 ATR
    assert row["Tc_risk"] == pytest.approx(1.0)


def test_close_through_cancels_k_for_good_even_if_a_later_bar_would_confirm():
    over = {
        33: (117.0, 117.5, 113.0, 114.5),  # touch, closes through: K cancelled
        34: (116.0, 117.0, 114.8, 116.5),  # would have confirmed
    }
    row, _ = _eval(over)
    assert row["k_status"] == "close_through" and row["K_fill"] == 0.0
    assert row["Tc_fill"] == 1.0  # T was filled at the first touch


def test_close_at_the_level_is_not_a_confirmation():
    row, _ = _eval({33: (117.0, 118.0, 114.0, 115.0)})
    assert row["k_status"] == "close_through"


def test_the_skipped_entry_when_the_next_open_is_beyond_the_stop():
    over = {33: (117.0, 118.0, 114.5, 116.0), 34: (114.3, 115.0, 114.0, 114.8)}
    row, _ = _eval(over)
    assert row["k_status"] == "gap_stop" and row["K_fill"] == 0.0
    assert row["Tc_fill"] == 1.0  # the limit order still filled on the touch bar


def test_a_bar_beyond_the_end_pivot_voids_the_level_for_both_arms():
    row, why = _eval({33: (126.0, 131.0, 124.0, 126.0)})  # 131 > 130 before any touch
    assert why == "voided" and row["Tc_fill"] == row["K_fill"] == 0.0
    # a bar that both touches the level and exceeds the pivot is voided as well
    row, why = _eval({33: (125.0, 131.0, 114.0, 120.0)})
    assert why == "voided"
    # but a touch first and the extension later leaves the filled trade alone
    row, why = _eval({33: (117.0, 118.0, 114.9, 116.0), 34: (116.0, 131.0, 116.0, 130)})
    assert why == "touched" and row["K_fill"] == 1.0


def test_a_gap_through_the_level_kills_it_for_both_arms():
    row, why = _eval({33: (114.8, 118.0, 114.0, 117.0)})
    assert why == "gap_through" and row["Tc_fill"] == row["K_fill"] == 0.0


def test_a_level_traded_through_before_the_leg_was_known_is_not_a_signal():
    leg = up_leg()
    lb = bars({32: (128.0, 128.5, 114.0, 127.0)})  # the confirmation bar trades below
    assert evaluate_signal(lb, leg, 0.5) == (None, "pre_touched")


def test_a_signal_without_the_full_life_inside_the_segment_is_cut():
    leg = up_leg(seg_end=CONF + C.EXPIRY_BARS)  # expiry bar == seg_end: not available
    assert evaluate_signal(bars({}), leg, 0.5) == (None, "cut")
    leg = up_leg(seg_end=CONF + C.EXPIRY_BARS + 1)
    row, why = evaluate_signal(bars({}), leg, 0.5)
    assert why == "no_touch" and row["K_fill"] == 0.0


def test_the_trade_is_closed_at_the_same_absolute_expiry_bar_for_both_arms():
    # T fills on bar 33; K enters on bar 34; nothing hits until the expiry bar
    hold = (115.4, 115.6, 115.2, 115.5)
    over = {
        33: (117.0, 118.0, 114.9, 116.5),
        CONF + C.EXPIRY_BARS: (115.5, 115.8, 115.2, 115.7),
    }
    row, _ = _eval(over, default=hold)
    assert row["Tc1_exit"] == "time" and row["K1_exit"] == "time"
    assert row["Tc1_R"] == pytest.approx(_r(115.0, 115.7, 1.0))
    stop = 114.9 - 0.1
    assert row["K1_R"] == pytest.approx(_r(115.4, 115.7, 115.4 - stop))


def test_a_short_is_the_exact_mirror_of_a_long():
    over = {
        33: (117.0, 118.0, 114.5, 116.0),
        34: (116.2, 118.5, 116.0, 118.0),
        40: (118.0, 119.0, 110.0, 112.0),
    }
    lb = bars(over)
    long_row, _ = evaluate_signal(lb, up_leg(), 0.5, fee=0.0)
    short_row, _ = evaluate_signal(mirrored(lb), down_leg(), 0.5, fee=0.0)
    for key, value in long_row.items():
        if isinstance(value, float):
            assert short_row[key] == pytest.approx(value), key
        else:
            assert short_row[key] == value, key


def test_entry_decisions_do_not_read_later_bars():
    over = {33: (117.0, 118.0, 114.5, 116.0), 34: (116.2, 118.5, 116.0, 118.0)}
    base, _ = _eval(over)
    rng = np.random.default_rng(1)
    for _ in range(20):
        noise = {
            i: tuple(
                float(x)
                for x in (lambda p: (p, p + 1.5, p - 1.5, p + 0.3))(
                    rng.uniform(90, 140)
                )
            )
            for i in range(36, 70)
        }
        # never touch the level or the end pivot before the confirm bar and entry bar
        row, _ = _eval({**over, **noise})
        assert row["k_status"] == base["k_status"] == "filled"
        assert row["K_fill"] == base["K_fill"]
        assert row["Tc_fill"] == base["Tc_fill"]
        assert row["K_risk"] == pytest.approx(base["K_risk"])

"""The ladder trade on 1-minute bars: fills, stop, T1 half, stop to average (hk 8862).

Box 110 / 108 / 106 (weights .25/.25/.5), stop 104, T1 120: planned average 107.5,
risk 3.5. The market sits at 115 unless a test says otherwise.
"""

from __future__ import annotations

import pytest

from research.order_block import config as C
from research.order_block.sim import rule_state, simulate

from .helpers import MINUTES, candidate, grid, view_for

pytestmark = pytest.mark.unit
FEE = C.FEE_PER_SIDE


def run(edits, sign: int = 1, **kw):
    cand = candidate(sign, **kw)
    return simulate(view_for(sign, grid(edits)), cand, 0, MINUTES), cand


def test_no_touch_is_an_unfilled_candidate_worth_zero():
    res, _ = run({})
    assert res["exit"] == "unfilled" and not res["retest"] and res["net_R"] == 0.0
    assert res["deepest"] == 0


def test_a_full_ladder_then_the_wick_stop_loses_exactly_one_r_before_fees():
    res, cand = run(
        {
            10: {"lo": 109.0},  # top 110 (open 115: fills at the level)
            20: {"lo": 107.5},  # mid 108
            30: {"lo": 105.5},  # bottom 106, above the stop 104
            40: {"lo": 103.9},  # stop
        }
    )
    assert res["exit"] == "stopped" and res["stopped"] and res["deepest"] == 3
    assert res["gross_R"] == pytest.approx(
        -1.0
    )  # .25*(104-110)+.25*(104-108)+.5*(104-106) = -3.5
    fees = FEE * (0.25 * 110 + 0.25 * 108 + 0.5 * 106 + 104)
    assert res["net_R"] == pytest.approx((-3.5 - fees) / 3.5)
    assert not res["amb_fill_stop"]


def test_fill_and_stop_in_one_minute_is_counted_and_resolved_against_the_trade():
    res, _ = run({10: {"lo": 103.0}})  # one minute sweeps every rung and the stop
    assert res["exit"] == "stopped" and res["amb_fill_stop"]
    assert res["gross_R"] == pytest.approx(-1.0)


def test_a_gap_down_fills_at_the_open_and_stops_at_the_open():
    res, _ = run({10: {"o": 100.0, "h": 100.0, "lo": 99.0, "c": 99.5}})
    # fills at min(level, open) = 100 for all rungs, stops at min(stop, open) = 100
    assert res["exit"] == "stopped"
    assert res["gross_R"] == pytest.approx(0.0)


def test_target_half_off_then_the_remainder_runs_to_the_expiry_close():
    res, _ = run({10: {"lo": 109.5}, 50: {"h": 121.0}})
    # only the top rung (110) is filled; T1 120 sells half (.125); the stop is 110,
    # T2 = 110 + 2*(120-110) = 130 is never reached; the rest closes at 115
    assert res["t1"] and res["exit"] == "t1_expiry" and res["deepest"] == 1
    gross = 0.125 * 120 + 0.125 * 115 - 0.25 * 110
    assert res["gross_R"] == pytest.approx(gross / 3.5)
    fees = FEE * (0.25 * 110 + 0.125 * 120 + 0.125 * 115)
    assert res["net_R"] == pytest.approx((gross - fees) / 3.5)


def test_t1_cancels_the_unfilled_rungs_and_the_stop_moves_to_the_average():
    res, _ = run(
        {
            10: {"lo": 109.5},  # top 110 filled
            50: {"h": 121.0},  # T1
            60: {
                "lo": 109.0
            },  # back through the new stop (the average 110): the rest leaves at 110
            70: {"lo": 105.0},  # would have filled mid/bottom, but they are cancelled
        }
    )
    assert res["exit"] == "t1_be" and res["deepest"] == 1
    gross = 0.125 * 120 + 0.125 * 110 - 0.25 * 110
    assert res["gross_R"] == pytest.approx(gross / 3.5)


def test_t2_is_twice_the_t1_distance_from_the_filled_average():
    res, _ = run({10: {"lo": 109.5}, 50: {"h": 121.0}, 80: {"h": 131.0}})
    assert res["exit"] == "t1_t2"
    gross = 0.125 * 120 + 0.125 * 130 - 0.25 * 110
    assert res["gross_R"] == pytest.approx(gross / 3.5)


def test_the_target_is_never_credited_on_the_minute_of_the_first_fill():
    res, _ = run({10: {"lo": 109.0, "h": 121.0}})
    assert res["amb_fill_target"] and not res["t1"] and res["exit"] == "expiry_open"
    # a later minute that reaches T1 does count
    res, _ = run({10: {"lo": 109.0, "h": 121.0}, 20: {"h": 121.0}})
    assert res["t1"]


def test_a_minute_that_reaches_both_the_stop_and_the_target_is_a_stop():
    res, _ = run({10: {"lo": 105.0}, 30: {"lo": 103.0, "h": 121.0}})
    assert res["exit"] == "stopped" and res["amb_stop_target"]
    assert not res["t1"]


def test_the_target_minute_that_also_reaches_the_new_stop_exits_at_the_average():
    res, _ = run({10: {"lo": 109.5}, 30: {"lo": 109.0, "h": 121.0}})
    assert res["exit"] == "t1_be" and res["amb_t1_stop"]
    gross = 0.125 * 120 + 0.125 * 110 - 0.25 * 110
    assert res["gross_R"] == pytest.approx(gross / 3.5)


def test_a_position_that_neither_stops_nor_reaches_t1_closes_at_the_expiry():
    res, _ = run({10: {"lo": 107.0}})  # top and mid filled, then back to 115
    assert res["exit"] == "expiry_open" and res["deepest"] == 2
    gross = 0.25 * (115 - 110) + 0.25 * (115 - 108)
    assert res["gross_R"] == pytest.approx(gross / 3.5)


def test_a_short_is_the_same_trade_in_the_mirrored_market():
    edits = {
        10: {"lo": 109.5},
        50: {"h": 121.0},
        80: {"h": 131.0},
    }
    long_res, _ = run(edits, 1)
    short_res, _ = run(edits, -1)
    for key in ("exit", "gross_R", "net_R", "deepest", "t1"):
        assert (
            short_res[key] == pytest.approx(long_res[key])
            if key.endswith("R")
            else short_res[key] == long_res[key]
        )


def test_a_life_with_a_missing_minute_is_refused_before_any_outcome():
    arrays = list(grid({}))
    arrays[3][100] = float("nan")
    res = simulate(view_for(1, tuple(arrays)), candidate(), 0, MINUTES)
    assert res["status"] == "gap_minutes"


def test_the_board_state_of_the_box_invalidates_on_a_close_beyond_without_an_earlier_touch():
    cand = candidate()
    n = 120

    def bars_with(edits):
        import numpy as np

        o = np.full(n, 115.0)
        h = np.full(n, 115.0)
        lo = np.full(n, 115.0)
        c = np.full(n, 115.0)
        for i, e in edits.items():
            lo[i], c[i] = e
        return o, h, lo, c

    f = cand.formed_i
    # the first bar after formation plunges through the box and closes below the bottom
    assert rule_state(bars_with({f + 1: (100.0, 100.0)}), cand) == "invalidated"
    # an earlier touch without a close beyond, then a close beyond: not invalidated
    assert (
        rule_state(bars_with({f + 1: (109.0, 112.0), f + 2: (100.0, 100.0)}), cand)
        == "stopped"
    )
    assert rule_state(bars_with({f + 1: (109.0, 112.0)}), cand) == "expired_touched"
    assert rule_state(bars_with({}), cand) == "expired_untouched"

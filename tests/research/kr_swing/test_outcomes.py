from __future__ import annotations

import math

import pytest

from research.kr_swing.config import ROUND_TRIP_COST
from research.kr_swing.outcomes import score_signal
from tests.research.kr_swing.helpers import calendar, listing_rows, panel_of

pytestmark = pytest.mark.unit

N = 40
J = 10  # signal session; entry session 11
DAYS = calendar(N)


def _score(*, e_end: int = N - 1, terminal_at: int | None = None, **series):
    close = series.pop("close", [100.0] * N)
    if "open" in series:
        series["open_"] = series.pop("open")
    # A second, long-lived listing keeps the market calendar at N sessions.
    panel = panel_of(
        listing_rows("AAA", DAYS, close=close, terminal_at=terminal_at, **series),
        listing_rows("ZZZ", DAYS, close=100.0),
    )
    return score_signal(panel, 0, J, e_end)


def _series(base: float = 100.0, **overrides: dict[int, float]):
    out = {name: [base] * N for name in ("open", "high", "low", "close")}
    for name, changes in overrides.items():
        for k, v in changes.items():
            out[name][k] = v
    return out


def test_entry_is_the_next_open_not_the_signal_close():
    row = _score(**_series(open={11: 101.0}))
    assert row["status"] == "entered"
    assert row["entry"] == 101.0
    assert row["close_signal"] == 100.0


@pytest.mark.parametrize(
    ("next_open", "status"),
    [(103.0, "entered"), (103.01, "unfilled"), (110.0, "unfilled")],
)
def test_unfilled_only_when_the_open_gaps_above_the_cap(next_open, status):
    row = _score(**_series(open={11: next_open}, high={11: 111.0}))
    assert row["status"] == status


def test_horizons_are_closes_of_t_plus_k_net_of_the_round_trip():
    row = _score(**_series(close={11: 102.0, 15: 104.0, 30: 90.0}, high={30: 100.0}))
    assert row["d1"] == pytest.approx(102 / 100 - 1 - ROUND_TRIP_COST)
    assert row["d5"] == pytest.approx(104 / 100 - 1 - ROUND_TRIP_COST)
    assert row["d20"] == pytest.approx(90 / 100 - 1 - ROUND_TRIP_COST)
    assert (row["d1_state"], row["d5_state"], row["d20_state"]) == (
        "complete",
        "complete",
        "complete",
    )


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"high": {13: 110.0}}, "target"),
        ({"low": {12: 93.0}}, "stop"),
        ({"high": {14: 110.0}, "low": {14: 93.0}}, "unresolved"),
        ({"high": {13: 109.99}, "low": {13: 93.01}}, "none"),
        ({"high": {12: 110.0}, "low": {13: 90.0}}, "target"),
        ({"low": {12: 90.0}, "high": {13: 120.0}}, "stop"),
    ],
)
def test_first_touch_is_decided_by_the_earlier_bar(changes, expected):
    row = _score(**_series(**changes))
    assert row["touch"] == expected
    assert row["window_state"] == "complete"


def test_the_entry_session_bar_counts_for_the_touch_scan():
    row = _score(**_series(high={11: 110.0}))
    assert row["touch"] == "target"


def test_an_unknown_bar_before_any_touch_makes_the_result_unknown():
    state = ["valid"] * N
    state[12] = "invalid_ohlc"
    row = _score(state=state, **_series(high={14: 110.0}))
    assert row["touch"] == "unknown"
    assert row["unknown_bars"] >= 1
    assert math.isnan(row["mfe"]) and math.isnan(row["mae"])


def test_a_touch_before_the_unknown_bar_stands():
    state = ["valid"] * N
    state[20] = "invalid_ohlc"
    row = _score(state=state, **_series(high={13: 110.0}))
    assert row["touch"] == "target"


def test_unknown_bar_with_no_touch_is_unknown_not_none():
    state = ["valid"] * N
    state[25] = "invalid_ohlc"
    assert _score(state=state, **_series())["touch"] == "unknown"


def test_mfe_and_mae_are_gross_excursions_over_the_complete_window():
    row = _score(**_series(high={13: 108.0}, low={16: 95.0}))
    assert row["mfe"] == pytest.approx(0.08)
    assert row["mae"] == pytest.approx(-0.05)


def test_an_incomplete_window_is_in_window_and_never_a_miss():
    row = _score(e_end=20, **_series(close={11: 102.0}))
    assert row["window_state"] == "in_window"
    assert row["touch"] == "pending"
    assert row["d1_state"] == "complete"
    assert row["d5_state"] == "complete"
    assert row["d20_state"] == "in_window"
    assert math.isnan(row["d20"])
    assert math.isnan(row["mfe"])


def test_a_touch_seen_before_the_split_end_is_kept_but_the_window_stays_in_window():
    row = _score(e_end=20, **_series(high={13: 110.0}))
    assert row["touch"] == "target"
    assert row["window_state"] == "in_window"


def test_nothing_after_the_split_end_is_read():
    # A stop that only happens after e_end must not be seen.
    row = _score(e_end=20, **_series(low={25: 50.0}, close={25: 50.0}))
    assert row["touch"] == "pending"


def test_listing_ending_inside_the_window_settles_at_its_last_close_apart():
    row = _score(terminal_at=14, **_series(close={13: 97.0, 14: 96.0}))
    assert row["d20_state"] == "terminal_settled"
    assert row["d20"] == pytest.approx(96 / 100 - 1 - ROUND_TRIP_COST)
    assert row["d5_state"] == "terminal_settled"
    assert row["d1_state"] == "complete"
    assert row["window_state"] == "ended"
    assert row["touch"] == "ended_no_touch"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"state_at_11": "no_trade"}, "no_trade"),
        ({"state_at_11": "invalid_ohlc"}, "invalid_ohlc"),
    ],
)
def test_no_entry_when_the_next_session_has_no_confirmed_bar(kwargs, reason):
    state = ["valid"] * N
    state[11] = kwargs["state_at_11"]
    row = _score(state=state)
    assert row["status"] == "no_entry_bar"
    assert row["reason"] == reason
    assert row["touch"] == "no_entry"
    assert row["d20_state"] == "no_entry"


def test_no_entry_when_the_listing_ended_at_the_signal_session():
    row = _score(terminal_at=J)
    assert (row["status"], row["reason"]) == ("no_entry_bar", "listing_ended")


def test_signal_on_the_last_session_of_the_split_has_no_next_session_to_read():
    row = _score(e_end=J)
    assert row["status"] == "in_window_before_entry"


def test_a_terminal_flag_on_the_split_final_session_is_not_yet_knowable():
    # The listing's last row is the split's last session; the export only
    # publishes the ending with the next session, after the cutoff.
    row = _score(e_end=14, terminal_at=14, **_series(close={13: 97.0, 14: 96.0}))
    assert row["d20_state"] == "in_window"
    assert math.isnan(row["d20"])
    assert row["window_state"] == "in_window"
    assert row["touch"] == "pending"


def test_the_same_terminal_flag_settles_once_the_split_covers_its_publication():
    row = _score(e_end=15, terminal_at=14, **_series(close={13: 97.0, 14: 96.0}))
    assert row["d20_state"] == "terminal_settled"
    assert row["window_state"] == "ended"


def test_a_horizon_before_the_ending_is_knowable_is_not_settled_from_it():
    # last row 14, published for session 15; D+5 is session 15 (j=10): known.
    row = _score(e_end=39, terminal_at=14, **_series(close={14: 96.0}))
    assert row["d5_state"] == "terminal_settled"
    assert row["d1_state"] == "complete"


def test_touch_table_counts_open_windows_and_ended_listings_separately():
    import pandas as pd

    from research.kr_swing.summary import touch_table

    rows = pd.DataFrame(
        {
            "status": ["entered"] * 3,
            "window_state": ["in_window", "ended", "ended"],
            "touch": ["target", "target", "ended_no_touch"],
            "mfe": [float("nan")] * 3,
            "mae": [float("nan")] * 3,
        }
    )
    table = touch_table(rows)
    assert table["in_window"]["entries"] == 1 and table["in_window"]["target"] == 1
    assert table["ended"]["entries"] == 2
    assert table["ended"]["target"] == 1 and table["ended"]["ended_no_touch"] == 1

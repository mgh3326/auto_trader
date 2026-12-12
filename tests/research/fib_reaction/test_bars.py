from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.fib_reaction.bars import aggregate, epoch

pytestmark = pytest.mark.unit


def _frame(minutes, start="2024-01-01 00:00", unit="us"):
    times = pd.date_range(start, periods=len(minutes), freq="min", tz="UTC").as_unit(
        unit
    )
    rows = {
        "open_time": times,
        "open": [str(m[0]) for m in minutes],
        "high": [str(m[1]) for m in minutes],
        "low": [str(m[2]) for m in minutes],
        "close": [str(m[3]) for m in minutes],
    }
    return pd.DataFrame(rows)


@pytest.mark.parametrize("unit", ["ns", "us", "ms"])
def test_a_complete_hour_aggregates_ohlc_whatever_the_datetime_resolution(unit):
    minutes = [(10 + i, 11 + i, 9 + i, 10.5 + i) for i in range(60)]
    lo_t = epoch("2024-01-01")
    got = aggregate(_frame(minutes, unit=unit), 60, lo_t, lo_t + 3600)
    assert got["ok"].tolist() == [True]
    assert got["o"][0] == 10 and got["c"][0] == 69.5
    assert got["h"][0] == 70 and got["lo"][0] == 9


def test_a_missing_minute_makes_the_bar_unknown_not_zero():
    minutes = [(10, 11, 9, 10)] * 120
    frame = _frame(minutes)
    frame = frame.drop(index=75)  # one minute of the second hour is gone
    lo_t = epoch("2024-01-01")
    got = aggregate(frame, 60, lo_t, lo_t + 7200)
    assert got["ok"].tolist() == [True, False]
    assert np.isnan(got["h"][1])


def test_a_four_hour_bar_needs_all_240_minutes_and_is_utc_aligned():
    minutes = [(1, 2, 0.5, 1.5)] * 480
    lo_t = epoch("2024-01-01")
    got = aggregate(_frame(minutes), 240, lo_t, lo_t + 480 * 60)
    assert got["ok"].tolist() == [True, True]
    short = aggregate(_frame(minutes[:479]), 240, lo_t, lo_t + 480 * 60)
    assert short["ok"].tolist() == [True, False]

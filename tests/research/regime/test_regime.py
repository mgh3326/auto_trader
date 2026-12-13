from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from research.fib_reaction.bars import BarSeries
from research.regime import HOUR, Thresholds, classify, freeze
from research.regime.__main__ import attach


def bars(prices):
    close = np.asarray(prices, dtype=float)
    return BarSeries(
        "BTCUSDT",
        "1h",
        60,
        0,
        np.ones(len(close), dtype=bool),
        close,
        close + 0.1,
        close - 0.1,
        close,
        0,
        len(close) * HOUR,
    )


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ([100] * 170 + [70] * 90, True),
        ([100] * 170 + [70] * 180 + [57] * 73, False),
        ([100] * 260, False),
        ([100] * 170 + [70] * 90 + [70] * 721, False),
    ],
)
def test_drop_range(prices, expected):
    # The second fixture makes a smaller, sub-threshold leg below the original floor.
    assert bool(classify(bars(prices), Thresholds(0.25, 0.01))[-1]) is expected


def test_future_bar_changes_nothing():
    prices = [100] * 170 + [70] * 90
    qualified = classify(bars(prices), Thresholds(0.25, 0.01))
    extended = classify(bars(prices + [30, 300]), Thresholds(0.25, 0.01))
    assert qualified[-1]
    np.testing.assert_array_equal(qualified, extended[: len(prices)])


def test_percentiles_ignore_bars_outside_exploration():
    prices = [100] * 170 + [70] * 90
    base = bars([300] * 180 + prices + [30] * 180)
    changed = bars([40] * 180 + prices + [500] * 180)
    assert freeze(base, 180 * HOUR, 440 * HOUR) == freeze(
        changed, 180 * HOUR, 440 * HOUR
    )


def test_label_attachment_preserves_both_original_populations():
    series = bars([100] * 170 + [70] * 90)
    labels = classify(series, Thresholds(0.25, 0.01))
    rows = pd.DataFrame(
        {
            "symbol": [series.symbol] * 4,
            "formed_t": [200 * HOUR, 260 * HOUR] * 2,
            "tf": ["1h", "4h", "4h", "1h"],
            "arm": ["FVG E", "FVG E", "OB E", "OB E"],
        }
    )
    tagged = attach(rows, {series.symbol: (series, labels)})
    pd.testing.assert_frame_equal(tagged.drop(columns="regime"), rows)
    assert tagged.regime.tolist() == ["N", "R", "N", "R"]


def test_missing_hour_never_bridges_range():
    series = bars([100] * 170 + [70] * 90)
    valid = series.ok.copy()
    valid[-2] = False
    assert not classify(replace(series, ok=valid), Thresholds(0.25, 0.01))[-1]

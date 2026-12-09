from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from app.core.upbit_tick import UPBIT_KRW_TICK_TABLE
from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.bars import wilder_atr
from research.upbit_support_ladder.ticks import TICK_TABLE, ceil_to_tick, floor_to_tick

from .helpers import make_panel, rebuild, set_minute

pytestmark = pytest.mark.unit


def test_tick_table_matches_the_app_table():
    assert TICK_TABLE == UPBIT_KRW_TICK_TABLE


@pytest.mark.parametrize(
    ("price", "floor", "ceil"),
    [
        (80_123_456.0, 80_123_000.0, 80_124_000.0),
        (4_000_500.0, 4_000_000.0, 4_001_000.0),
        (3_333.7, 3_333.0, 3_334.0),
        (23_456.0, 23_450.0, 23_460.0),
        (212_345.0, 212_300.0, 212_400.0),
        (3_333.0, 3_333.0, 3_333.0),
    ],
)
def test_floor_and_ceil_to_tick(price, floor, ceil):
    assert floor_to_tick(price) == floor
    assert ceil_to_tick(price) == ceil
    assert Decimal(repr(floor_to_tick(price))) % Decimal("1") == 0 or price < 1000


def test_fifteen_minute_bar_is_built_from_its_minutes():
    panel, arrs = make_panel(n_slots=4, price=100.0)
    for m, (o, h, low, c) in enumerate(
        [(100, 101, 99, 100.5), (100.5, 103, 100, 102), (102, 102.5, 98, 99)]
    ):
        set_minute(arrs, 15 + m, o, h, low, c)
    for m in range(18, 30):
        arrs["o"][m] = arrs["h"][m] = arrs["l"][m] = arrs["c"][m] = np.nan
    panel = rebuild(arrs)
    assert panel.s_open[1] == 100.0 and panel.s_close[1] == 99.0
    assert panel.s_high[1] == 103.0 and panel.s_low[1] == 98.0
    assert panel.s_count[1] == 3


def test_a_slot_without_minutes_is_nan_not_filled():
    panel, arrs = make_panel(n_slots=4, price=100.0)
    for m in range(15, 30):
        arrs["o"][m] = arrs["h"][m] = arrs["l"][m] = arrs["c"][m] = np.nan
    panel = rebuild(arrs)
    assert np.isnan(panel.s_close[1]) and panel.s_count[1] == 0
    assert not np.isnan(panel.s_close[0]) and not np.isnan(panel.s_close[2])


def test_wilder_atr_seed_and_recursion():
    n = 20
    high = np.arange(n, dtype=float) + 2.0
    low = np.arange(n, dtype=float)
    close = np.arange(n, dtype=float) + 1.0
    atr = wilder_atr(high, low, close)
    assert np.all(np.isnan(atr[: C.ATR_PERIOD - 1]))
    # true ranges: bar 0 = 2 ; later bars = max(2, |h - pc|, |l - pc|) = 2
    assert atr[C.ATR_PERIOD - 1] == pytest.approx(2.0)
    assert atr[-1] == pytest.approx(2.0)
    high[15] = 30.0
    atr = wilder_atr(high, low, close)
    tr15 = 30.0 - low[15]
    expected = (2.0 * 13 + tr15) / 14
    assert atr[15] == pytest.approx(expected)


def test_atr_is_causal():
    """Changing a later bar never changes an earlier ATR value."""

    rng = np.random.default_rng(1)
    close = 100 + np.cumsum(rng.normal(size=60))
    high, low = close + 1, close - 1
    a = wilder_atr(high, low, close)
    high2 = high.copy()
    high2[50:] += 25
    b = wilder_atr(high2, low, close)
    assert np.allclose(a[:50], b[:50], equal_nan=True)

"""Hand-built legs and bars for the entry_confirm tests (hk 8853)."""

from __future__ import annotations

import numpy as np

from research.entry_confirm.entries import LongBars, long_bars
from research.fib_reaction.bars import series_from_arrays
from research.fib_reaction.legs import Leg

N = 90
CONF = 32
FAR = (125.0, 126.0, 124.0, 125.0)  # o, h, lo, c: never near the 115 level
MIRROR = 260.0


def up_leg(*, seg_end: int = N) -> Leg:
    """Up-leg 100 -> 130, ATR 1: the 0.5 level is 115 (stop 114, 1R 116, 2R 117)."""

    return Leg(
        symbol="TESTUSDT",
        tf="1h",
        direction=1,
        start_i=20,
        end_i=30,
        start_price=100.0,
        end_price=130.0,
        conf_i=CONF,
        atr=1.0,
        seg_end=seg_end,
        leg_id="TESTUSDT:1h:0:1",
        conf_end_t=0,
    )


def down_leg(*, seg_end: int = N) -> Leg:
    """The up-leg mirrored around ``MIRROR`` (160 -> 130), same ATR."""

    return Leg(
        symbol="TESTUSDT",
        tf="1h",
        direction=-1,
        start_i=20,
        end_i=30,
        start_price=MIRROR - 100.0,
        end_price=MIRROR - 130.0,
        conf_i=CONF,
        atr=1.0,
        seg_end=seg_end,
        leg_id="TESTUSDT:1h:0:2",
        conf_end_t=0,
    )


def bars(over: dict[int, tuple], *, default=FAR, n: int = N) -> LongBars:
    """Bars as ``(o, h, lo, c)`` tuples; bars 31, 32 stay far above the level."""

    rows = dict.fromkeys(range(n), default)
    rows[31] = (129.0, 129.5, 127.0, 128.0)
    rows[32] = (128.0, 128.5, 126.0, 127.0)
    rows.update(over)
    o, h, lo, c = (np.array([rows[i][k] for i in range(n)]) for k in range(4))
    return long_bars(series_from_arrays("TESTUSDT", "1h", o, h, lo, c), 1)


def mirrored(lb: LongBars) -> LongBars:
    """The same bars as a short: prices ``M - p``, highs and lows swapped."""

    series = series_from_arrays(
        "TESTUSDT",
        "1h",
        MIRROR - lb.o,
        MIRROR - lb.lo,
        MIRROR - lb.hi,
        MIRROR - lb.c,
    )
    return long_bars(series, -1)

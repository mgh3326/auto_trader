"""Hand-built bars, boxes and minute grids for the order block tests (hk 8862)."""

from __future__ import annotations

import numpy as np

from research.fib_reaction.bars import series_from_arrays
from research.order_block import config as C
from research.order_block.data import Minutes
from research.order_block.detect import Candidate

MINUTES = 60  # 1h timeframe
SIZE = C.EXPIRY_BARS * MINUTES


def candidate(sign: int = 1, **kw) -> Candidate:
    """A long-space box 110/108/106, stop 104, T1 120 (planned average 107.5, risk 3.5)."""

    base = {
        "symbol": "TESTUSDT",
        "tf": "1h",
        "kind": "E",
        "sign": sign,
        "box_i": 40,
        "formed_i": 41,
        "formed_t": 0,
        "seg_end": 200,
        "top": 110.0,
        "mid": 108.0,
        "bottom": 106.0,
        "stop": 104.0,
        "t1": 120.0,
        "atr": 1.0,
        "swept": False,
        "at_channel": False,
        "anchor": "TESTUSDT:1h:1:30",
        "week": "2024-W01",
    }
    base.update(kw)
    return Candidate(**base)


def grid(edits: dict[int, dict], base: float = 115.0) -> np.ndarray:
    """Long-space minute arrays ``(o, h, lo, c)`` of one life; ``edits`` maps minute -> fields."""

    o = np.full(SIZE, base)
    h = np.full(SIZE, base)
    lo = np.full(SIZE, base)
    c = np.full(SIZE, base)
    for m, e in edits.items():
        o[m] = e.get("o", base)
        h[m] = e.get("h", max(base, e.get("o", base), e.get("c", base)))
        lo[m] = e.get("lo", min(base, e.get("o", base), e.get("c", base)))
        c[m] = e.get("c", base)
    return o, h, lo, c


def view_for(sign: int, long_arrays) -> tuple:
    """The ``Minutes.view(sign)`` of a market whose long-space path is ``long_arrays``."""

    o, h, lo, c = long_arrays
    if sign > 0:
        m = Minutes(0, o, h, lo, c)
    else:  # the market a short trades: long space is its mirror
        m = Minutes(0, -o, -lo, -h, -c)
    return m.view(sign)


def bars(rows, symbol: str = "BTCUSDT", tf: str = "1h"):
    """A closed-bar series from ``(o, h, lo, c)`` tuples."""

    arr = np.array(rows, dtype=float)
    return series_from_arrays(symbol, tf, arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3])


def swing_series(*, box_low: float = 95.0, engulf_close: float = 104.0):
    """Flat 100s, a swing high 130 at bar 20, a swing low 90 at bar 30, a bearish box
    candle at bar 40 (o 102, c 98) engulfed by a bullish bar 41 (o 98, c 104)."""

    n = 120
    rows = [(100.0, 101.0, 99.0, 100.0)] * n
    rows[20] = (100.0, 130.0, 99.0, 101.0)
    rows[30] = (100.0, 101.0, 90.0, 100.0)
    rows[40] = (102.0, 102.5, box_low, 98.0)
    rows[41] = (98.0, engulf_close + 1.0, 97.0, engulf_close)
    for i in range(42, n):
        rows[i] = (104.0, 105.0, 103.0, 104.0)
    return bars(rows)

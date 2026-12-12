"""Hand-built bar series for the fib_reaction tests."""

from __future__ import annotations

import numpy as np

from research.fib_reaction.bars import BarSeries, series_from_arrays

HOUR = 3600


def flat(n: int, price: float = 100.0, rng: float = 1.0):
    """``n`` bars with a constant range ``rng`` around ``price`` (ATR == rng)."""

    h = np.full(n, price + rng / 2)
    lo = np.full(n, price - rng / 2)
    c = np.full(n, price)
    return h, lo, c


def series(h, lo, c, *, ok=None, tf: str = "1h", t0: int = 0) -> BarSeries:
    h, lo, c = (np.asarray(x, dtype=float) for x in (h, lo, c))
    return series_from_arrays("TESTUSDT", tf, c, h, lo, c, ok=ok, t0=t0)


def up_leg_series(*, tail=None, atr: float = 1.0):
    """A clean up-leg: low pivot at bar 20 (price 100), high pivot at bar 30.

    Bars 0..19 are flat noise (range ``atr``) so ATR(14) == ``atr`` and the pivot
    low at 20 is strict; bars 21..29 rise; the pivot high at 30 is 130 (a 30-point
    leg = 30 ATR, far above the 4-ATR filter). ``tail`` are the bars after 32.
    """

    n = 33
    h = np.full(n, 0.0)
    lo = np.full(n, 0.0)
    c = np.full(n, 0.0)
    h[:20], lo[:20], c[:20] = (
        np.full(20, 105.0),
        np.full(20, 104.0),
        np.full(20, 104.5),
    )
    # the swing low at 20
    h[20], lo[20], c[20] = 101.0, 100.0, 100.5
    for i in range(21, 30):
        base = 100.5 + (i - 20) * 3.0
        h[i], lo[i], c[i] = base + 0.9, base - 0.1, base + 0.5
    h[30], lo[30], c[30] = 130.0, 129.0, 129.5  # pivot high
    h[31], lo[31], c[31] = 129.0, 128.0, 128.5
    h[32], lo[32], c[32] = 128.0, 127.0, 127.5
    h, lo, c = h.tolist(), lo.tolist(), c.tolist()
    for bar in tail or []:
        h.append(bar[0])
        lo.append(bar[1])
        c.append(bar[2])
    return h, lo, c

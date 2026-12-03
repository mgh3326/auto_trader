"""Signal features and the comparison groups A, B, B_floor, C.

Every feature at session ``j`` is a trailing function of sessions ``<= j``
(the prior-200 highest high is shifted one session so it excludes ``j``). A
bar changed after ``j`` cannot change a signal at ``j``; a test proves it.

Missing bars stay missing. The export has no row for an ``invalid_ohlc``
session (close/high/low/volume all NaN), so windows tolerate a bounded number
of unknown sessions (``MIN_*`` literals) instead of filling them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from research.kr_boosting.panel import STATE_NO_TRADE, STATE_VALID, Panel
from research.kr_swing.config import (
    BREAKOUT_LOOKBACK,
    MIN_PRIOR_HIGHS,
    MIN_SMA_FRACTION,
    RS_LOOKBACK,
    SMA_LONG,
    SMA_MID,
    SMA_SHORT,
    TV_FLOOR_KRW,
    TV_MIN_KNOWN,
    TV_WINDOW,
)


@dataclass(frozen=True, slots=True)
class Features:
    valid: np.ndarray  # (L, S) bool: the confirmed, tradable bar of that session
    breakout: np.ndarray  # close_j > max(high_{j-200..j-1}) with >= 180 known
    aligned: np.ndarray  # SMA20 > SMA60 > SMA120 on closes through j
    floor: np.ndarray  # 20-session median traded value >= 3e9 KRW
    ret60: np.ndarray  # close_j / close_{j-60} - 1, NaN when either is unknown
    tv20: np.ndarray  # 20-session median traded value (close x volume), KRW
    prior_high_known: np.ndarray  # known highs among the prior 200 sessions


def _roll(arr: np.ndarray, window: int, min_periods: int, fn: str) -> np.ndarray:
    frame = pd.DataFrame(arr.T)
    return getattr(frame.rolling(window, min_periods=min_periods), fn)().to_numpy().T


def _shift1(arr: np.ndarray) -> np.ndarray:
    out = np.full_like(arr, np.nan, dtype=np.float64)
    out[:, 1:] = arr[:, :-1]
    return out


def traded_value(panel: Panel) -> np.ndarray:
    """close x volume for a confirmed bar, 0 for a no-trade session, else NaN.

    The corpus ``value`` column is not in the export, so traded value is the
    close x volume proxy (README of kr_corpus/backtest). It is not the
    exchange-reported 거래대금.
    """
    tv = np.full(panel.state.shape, np.nan, dtype=np.float64)
    valid = panel.state == STATE_VALID
    tv[valid] = panel.close[valid] * panel.volume[valid]
    tv[panel.state == STATE_NO_TRADE] = 0.0
    return tv


def compute_features(panel: Panel) -> Features:
    valid = panel.state == STATE_VALID
    close = np.where(
        (panel.state == STATE_VALID) | (panel.state == STATE_NO_TRADE),
        panel.close,
        np.nan,
    )
    prior_high = _shift1(_roll(panel.high, BREAKOUT_LOOKBACK, MIN_PRIOR_HIGHS, "max"))
    prior_known = _shift1(
        _roll(
            np.isfinite(panel.high).astype(np.float64),
            BREAKOUT_LOOKBACK,
            1,
            "sum",
        )
    )
    with np.errstate(invalid="ignore"):
        breakout = valid & (close > prior_high) & (prior_known >= MIN_PRIOR_HIGHS)

    def sma(n: int) -> np.ndarray:
        return _roll(close, n, math.ceil(MIN_SMA_FRACTION * n), "mean")

    s20, s60, s120 = sma(SMA_SHORT), sma(SMA_MID), sma(SMA_LONG)
    with np.errstate(invalid="ignore"):
        aligned = (s20 > s60) & (s60 > s120)

    tv20 = _roll(traded_value(panel), TV_WINDOW, TV_MIN_KNOWN, "median")
    with np.errstate(invalid="ignore"):
        floor = tv20 >= TV_FLOOR_KRW

    ret60 = np.full_like(close, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        ret60[:, RS_LOOKBACK:] = close[:, RS_LOOKBACK:] / close[:, :-RS_LOOKBACK] - 1
    return Features(
        valid=valid,
        breakout=breakout,
        aligned=aligned,
        floor=floor,
        ret60=ret60,
        tv20=tv20,
        prior_high_known=prior_known,
    )


def _pairs(mask: np.ndarray) -> np.ndarray:
    """(i, j) pairs of a boolean (L, S) mask, ordered by session then listing."""
    i, j = np.nonzero(mask)
    order = np.lexsort((i, j))
    return np.stack([i[order], j[order]], axis=1)


def _rank_pct(values: np.ndarray) -> np.ndarray:
    return pd.Series(values).rank(pct=True, method="average").to_numpy()


def build_groups(
    feats: Features, first_j: int, last_j: int
) -> tuple[dict[str, np.ndarray], dict[str, int]]:
    """Signal pairs per group for signal sessions ``first_j..last_j``.

    A = breakout & aligned & floor; B = breakout and B_floor = breakout & floor,
    both only on sessions where A has a signal (same dates as A);
    C = per session, as many names as A has, chosen by the product of the
    percentile ranks of the 60-session return and the 20-session median traded
    value among floor-passing confirmed bars (ties: lower listing index).
    """
    window = np.zeros(feats.valid.shape, dtype=bool)
    window[:, first_j : last_j + 1] = True
    a_mask = feats.breakout & feats.aligned & feats.floor & window
    # B and B_floor are compared with A on the same dates: only sessions on
    # which A has at least one signal.
    a_dates = a_mask.any(axis=0)[None, :]
    b_mask = feats.breakout & window & a_dates
    bf_mask = feats.breakout & feats.floor & window & a_dates

    c_pairs: list[tuple[int, int]] = []
    shortfall = 0
    n_a = a_mask.sum(axis=0)
    for j in np.nonzero(n_a)[0]:
        eligible = np.nonzero(
            feats.floor[:, j] & feats.valid[:, j] & np.isfinite(feats.ret60[:, j])
        )[0]
        want = int(n_a[j])
        if len(eligible) <= want:
            shortfall += want - len(eligible)
            chosen = eligible
        else:
            score = _rank_pct(feats.ret60[eligible, j]) * _rank_pct(
                feats.tv20[eligible, j]
            )
            order = np.lexsort((eligible, -score))
            chosen = eligible[order[:want]]
        c_pairs.extend((int(i), int(j)) for i in chosen)
    c = (
        np.array(c_pairs, dtype=np.int64).reshape(-1, 2)
        if c_pairs
        else np.zeros((0, 2), dtype=np.int64)
    )
    groups = {
        "A": _pairs(a_mask),
        "B": _pairs(b_mask),
        "B_floor": _pairs(bf_mask),
        "C": c,
    }
    return groups, {"c_shortfall": shortfall}

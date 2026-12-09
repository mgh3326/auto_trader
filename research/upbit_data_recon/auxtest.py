"""Does an auxiliary input explain anything the Upbit price series does not?

Stated test (fixed before looking at results): pooled 15-minute panel over the
five markets, target = the next hour's Upbit log return (``fwd_ret``) or its
next-hour high-low range (``fwd_range``). Fit OLS on the first 70% of the
timestamps for (a) price-only features and (b) price-only plus one auxiliary
group, purging training rows whose target would run into the test period. On
the last 30% compare mean squared error; the statistic is the
out-of-sample R^2 gain ``1 - mse_b / mse_a``. A gain counts as an explanation
only if the 95% interval of a day-block bootstrap (resampling test days) lies
above zero. Features are known at the bar close; nothing looks ahead.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

BAR = 900  # seconds
LABEL_BARS = 4  # both targets look this many bars ahead


@dataclass(frozen=True)
class Panel:
    """Rows are (symbol, bar close); ``columns`` maps feature name -> values."""

    times: np.ndarray  # bar-close epoch seconds
    symbols: np.ndarray
    columns: dict[str, np.ndarray]


def trailing_return(close: np.ndarray, bars: int) -> np.ndarray:
    out = np.full(close.shape, np.nan)
    out[bars:] = np.log(close[bars:] / close[:-bars])
    return out


def forward_return(close: np.ndarray, bars: int) -> np.ndarray:
    out = np.full(close.shape, np.nan)
    out[:-bars] = np.log(close[bars:] / close[:-bars])
    return out


def forward_range(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, bars: int
) -> np.ndarray:
    """log(max high / min low) over the next ``bars`` bars, from the bar close."""
    out = np.full(close.shape, np.nan)
    for i in range(len(close) - bars):
        out[i] = math.log(
            high[i + 1 : i + 1 + bars].max() / low[i + 1 : i + 1 + bars].min()
        )
    return out


def rolling_std(x: np.ndarray, bars: int) -> np.ndarray:
    out = np.full(x.shape, np.nan)
    for i in range(bars, len(x)):
        window = x[i - bars + 1 : i + 1]
        if not np.isnan(window).any():
            out[i] = window.std(ddof=1)
    return out


def asof_values(
    stamps: Sequence[int], values: Sequence[float], at: np.ndarray, *, max_age: int
) -> np.ndarray:
    """Latest value with stamp <= at, NaN if older than ``max_age`` seconds."""
    s = np.asarray(stamps)
    v = np.asarray(values, dtype=float)
    out = np.full(at.shape, np.nan)
    idx = np.searchsorted(s, at, side="right") - 1
    ok = idx >= 0
    age = np.where(ok, at - s[np.clip(idx, 0, None)], np.inf)
    good = ok & (age <= max_age)
    out[good] = v[idx[good]]
    return out


def count_before(stamps: Sequence[float], at: np.ndarray, window: int) -> np.ndarray:
    s = np.sort(np.asarray(stamps))
    # events in [at - window, at): one received exactly at the bar close is not yet known
    return (
        np.searchsorted(s, at, side="left")
        - np.searchsorted(s, at - window, side="left")
    ).astype(float)


def _design(
    cols: Mapping[str, np.ndarray], names: Sequence[str], rows: np.ndarray
) -> np.ndarray:
    return np.column_stack([np.ones(rows.sum())] + [cols[n][rows] for n in names])


def _standardise(train: np.ndarray, test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean = train[:, 1:].mean(axis=0)
    sd = train[:, 1:].std(axis=0)
    sd[sd == 0] = 1.0
    a, b = train.copy(), test.copy()
    a[:, 1:] = (a[:, 1:] - mean) / sd
    b[:, 1:] = (b[:, 1:] - mean) / sd
    return a, b


def split_masks(
    times: np.ndarray, usable: np.ndarray, train_frac: float, label_seconds: int
) -> tuple[np.ndarray, np.ndarray]:
    """Train/test row masks with no label overlap across the split.

    A row at ``t`` has a target that runs until ``t + label_seconds``. A training
    row is kept only if that target ends at or before the cut, so no price from
    the test period reaches the fitted models; test rows are those after the cut."""
    cut = np.quantile(times[usable], train_frac)
    train = usable & (times + label_seconds <= cut)
    test = usable & (times > cut)
    return train, test


def oos_squared_errors(
    panel: Panel,
    target: str,
    base: Sequence[str],
    extra: Sequence[str],
    train_frac: float = 0.7,
    label_seconds: int = LABEL_BARS * BAR,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Per-test-row squared errors of (price-only, price+aux), bar times, and the
    errors of the train-mean forecast (to show the price-only model is not vacuous)."""
    names = [*base, *extra]
    usable = ~np.isnan(panel.columns[target])
    for n in names:
        usable &= ~np.isnan(panel.columns[n])
    train, test = split_masks(panel.times, usable, train_frac, label_seconds)
    y_tr, y_te = panel.columns[target][train], panel.columns[target][test]
    errs = []
    for cols in (base, names):
        x_tr, x_te = _standardise(
            _design(panel.columns, cols, train), _design(panel.columns, cols, test)
        )
        beta, *_ = np.linalg.lstsq(x_tr, y_tr, rcond=None)
        errs.append((y_te - x_te @ beta) ** 2)
    return errs[0], errs[1], panel.times[test], (y_te - y_tr.mean()) ** 2


def r2_gain(err_base: np.ndarray, err_aug: np.ndarray) -> float:
    return 1.0 - err_aug.mean() / err_base.mean()


def block_bootstrap_gain(
    err_base: np.ndarray,
    err_aug: np.ndarray,
    times: np.ndarray,
    *,
    reps: int = 2000,
    seed: int = 8592,
) -> tuple[float, float, float]:
    """Point gain and 95% interval, resampling whole UTC days of the test set."""
    days = (times // 86400).astype(int)
    unique = np.unique(days)
    by_day = [(err_base[days == d], err_aug[days == d]) for d in unique]
    rng = np.random.default_rng(seed)
    gains = np.empty(reps)
    for r in range(reps):
        pick = rng.integers(0, len(by_day), len(by_day))
        eb = np.concatenate([by_day[i][0] for i in pick])
        ea = np.concatenate([by_day[i][1] for i in pick])
        gains[r] = 1.0 - ea.mean() / eb.mean()
    lo, hi = np.quantile(gains, [0.025, 0.975])
    return r2_gain(err_base, err_aug), float(lo), float(hi)


def evaluate_group(
    panel: Panel, target: str, base: Sequence[str], extra: Sequence[str], **kw: float
) -> dict[str, float | int | bool]:
    eb, ea, t, em = oos_squared_errors(panel, target, base, extra, **kw)
    gain, lo, hi = block_bootstrap_gain(eb, ea, t)
    return {
        "test_rows": int(len(t)),
        "test_days": int(len(np.unique((t // 86400).astype(int)))),
        "price_only_r2_vs_train_mean": float(1.0 - eb.mean() / em.mean()),
        "gain": gain,
        "ci_lo": lo,
        "ci_hi": hi,
        "explains": bool(lo > 0),
    }

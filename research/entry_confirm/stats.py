"""Cluster sufficient statistics, bootstrap and the pre-registered verdict (hk 8853).

The unit of inference is the leg: every level of a leg shares one cluster, and a
bootstrap draw resamples whole legs. Every statistic is a ratio of per-leg sums, so
a draw is one weight vector times one matrix (as in ``research.fib_reaction``).

For a set of levels (F = Fibonacci, C = control) and an arm:

* ``fill_rate``    = fills / signals;
* ``win_rate``     = target hits / fills;
* ``avg_R``        = net R of fills / fills;
* ``expectancy``   = net R of all signals / signals (an unfilled signal is 0 R);
* ``mae``          = mean max adverse excursion of fills, in R (capped at 1);
* ``risk_atr``     = mean stop distance of fills, in ATR;
* ``K_minus_Tc`` / ``K_minus_To`` = expectancy(K) - expectancy(T), paired by signal.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from . import config as C

KEYS = tuple(f"{int(m)}" for m in C.TARGETS_R)
PER_M = ("R", "win", "mae")


def columns() -> list[str]:
    cols: list[str] = []
    for s in C.SETS:
        cols.append(f"{s}_n")
        for arm in C.ARMS:
            cols += [f"{s}_{arm}_fill", f"{s}_{arm}_risk"]
            cols += [f"{s}_{arm}{k}_{x}" for k in KEYS for x in PER_M]
    return cols


def cluster_matrix(
    events: pd.DataFrame, key: str = "leg_id"
) -> tuple[np.ndarray, list]:
    """Per-leg sums; one row per leg with at least one valid signal."""

    cols = columns()
    if events.empty:
        return np.zeros((0, len(cols))), cols
    index = sorted(events[key].unique())
    out = pd.DataFrame(index=index, dtype=float)
    for s in C.SETS:
        sub = events[events["set"] == s]
        g = sub.groupby(key)
        out[f"{s}_n"] = g["set"].count()
        for arm in C.ARMS:
            out[f"{s}_{arm}_fill"] = g[f"{arm}_fill"].sum()
            out[f"{s}_{arm}_risk"] = g[f"{arm}_risk"].sum()
            for k in KEYS:
                for x in PER_M:
                    out[f"{s}_{arm}{k}_{x}"] = g[f"{arm}{k}_{x}"].sum()
    out = out.fillna(0.0)
    return out[cols].to_numpy(dtype=float), cols


def estimates(S: np.ndarray, cols: list[str]) -> dict[str, np.ndarray]:
    ix = {c: i for i, c in enumerate(cols)}

    def col(name: str) -> np.ndarray:
        return S[..., ix[name]]

    out: dict[str, np.ndarray] = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for s in C.SETS:
            n = col(f"{s}_n")
            out[f"{s}.n"] = n
            for arm in C.ARMS:
                fill = col(f"{s}_{arm}_fill")
                out[f"{s}.{arm}.fill_rate"] = fill / n
                out[f"{s}.{arm}.risk_atr"] = col(f"{s}_{arm}_risk") / fill
                for k in KEYS:
                    r = col(f"{s}_{arm}{k}_R")
                    out[f"{s}.{arm}.{k}.win_rate"] = col(f"{s}_{arm}{k}_win") / fill
                    out[f"{s}.{arm}.{k}.avg_R"] = r / fill
                    out[f"{s}.{arm}.{k}.expectancy"] = r / n
                    out[f"{s}.{arm}.{k}.mae"] = col(f"{s}_{arm}{k}_mae") / fill
            for k in KEYS:
                rk = col(f"{s}_K{k}_R")
                out[f"{s}.K_minus_Tc.{k}"] = (rk - col(f"{s}_Tc{k}_R")) / n
                out[f"{s}.K_minus_To.{k}"] = (rk - col(f"{s}_To{k}_R")) / n
            out[f"{s}.K_minus_Tc.fill_rate"] = (
                col(f"{s}_K_fill") - col(f"{s}_Tc_fill")
            ) / n
    return out


def _clean(x: float) -> float | None:
    return float(x) if np.isfinite(x) else None


def bootstrap(
    events: pd.DataFrame,
    *,
    draws: int = C.BOOTSTRAP_DRAWS,
    seed: int = C.BOOTSTRAP_SEED,
    alpha: float = C.ALPHA,
    chunk: int = 200,
) -> dict[str, Any]:
    """Point estimates and percentile intervals, resampling whole legs."""

    M, cols = cluster_matrix(events)
    n = M.shape[0]
    point = {k: _clean(v) for k, v in estimates(M.sum(axis=0), cols).items()}
    res: dict[str, Any] = {"n_legs_with_signals": n, "point": point, "ci": {}}
    if n == 0:
        res["ci"] = {k: [None, None] for k in point}
        return res
    rng = np.random.default_rng(seed)
    pieces: dict[str, list[np.ndarray]] = {}
    probs = np.full(n, 1.0 / n)
    done = 0
    while done < draws:
        b = min(chunk, draws - done)
        W = rng.multinomial(n, probs, size=b).astype(float)
        for k, v in estimates(W @ M, cols).items():
            pieces.setdefault(k, []).append(v)
        done += b
    for k, parts in pieces.items():
        arr = np.concatenate(parts)
        if np.isfinite(arr).sum() < 0.9 * len(arr):
            res["ci"][k] = [None, None]
            continue
        lo, hi = np.nanquantile(arr, [alpha / 2, 1 - alpha / 2])
        res["ci"][k] = [float(lo), float(hi)]
    return res


def _ci(boot: dict[str, Any], key: str) -> tuple[float, float] | None:
    ci = boot["ci"].get(key)
    if not ci or ci[0] is None or ci[1] is None:
        return None
    return float(ci[0]), float(ci[1])


def verdict(boot: dict[str, Any], n_legs: int, s: str = "F") -> str:
    """Pre-registered rule for one timeframe and one level set.

    ``K_BETTER``  : for both 1R and 2R the interval of K - To (K against the
                    *optimistic* T) lies above 0.
    ``T_BETTER``  : for both 1R and 2R the interval of K - Tc (K against the
                    *conservative* T) lies below 0.
    ``NO_DIFFERENCE``: for both targets both intervals lie inside +-margin.
    Otherwise ``INCONCLUSIVE``; fewer than ``MIN_CLUSTERS`` legs is
    ``INSUFFICIENT_SAMPLE``.
    """

    if n_legs < C.MIN_CLUSTERS:
        return "INSUFFICIENT_SAMPLE"
    to = [_ci(boot, f"{s}.K_minus_To.{k}") for k in KEYS]
    tc = [_ci(boot, f"{s}.K_minus_Tc.{k}") for k in KEYS]
    if any(x is None for x in to + tc):
        return "INSUFFICIENT_SAMPLE"
    if all(x[0] > 0 for x in to):  # type: ignore[index]
        return "K_BETTER"
    if all(x[1] < 0 for x in tc):  # type: ignore[index]
        return "T_BETTER"
    m = C.EQUIVALENCE_MARGIN_R
    if all(-m < x[0] and x[1] < m for x in to + tc):  # type: ignore[index]
        return "NO_DIFFERENCE"
    return "INCONCLUSIVE"


def signal_status_counts(events: pd.DataFrame) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for s in C.SETS:
        sub = events[events["set"] == s]
        out[s] = {
            "signals": int(len(sub)),
            **{f"status/{k}": int(v) for k, v in sub["status"].value_counts().items()},
            **{f"k/{k}": int(v) for k, v in sub["k_status"].value_counts().items()},
        }
    return out


def exit_mix(events: pd.DataFrame) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for s in C.SETS:
        sub = events[events["set"] == s]
        for arm in C.ARMS:
            filled = sub[sub[f"{arm}_fill"] > 0]
            for k in KEYS:
                counts = filled[f"{arm}{k}_exit"].value_counts()
                out[f"{s}.{arm}.{k}"] = {
                    kind: int(counts.get(kind, 0))
                    for kind in ("target", "stop", "time")
                }
    return out


def analyze(events: pd.DataFrame) -> dict[str, Any]:
    """Everything a report needs for one window, per timeframe."""

    out: dict[str, Any] = {}
    for tf in C.TIMEFRAMES:
        ev = events[events["tf"] == tf]
        boot = bootstrap(ev)
        legs = {s: int(ev[ev["set"] == s]["leg_id"].nunique()) for s in C.SETS}
        verdicts = {s: verdict(boot, legs[s], s) for s in C.SETS}
        out[tf] = {
            "legs_with_signals": legs,
            "verdict": verdicts,
            "same_verdict_for_fib_and_control": verdicts["F"] == verdicts["C"],
            "bootstrap": boot,
            "signal_status": signal_status_counts(ev),
            "exit_mix": exit_mix(ev),
        }
    return out

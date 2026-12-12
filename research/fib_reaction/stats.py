"""Cluster sufficient statistics, bootstrap and the pre-registered verdict (hk 8846).

The unit of inference is the cluster (a leg for the decision; a UTC week as a
robustness check), never the event. Every statistic is a function of per-cluster
sums, so a bootstrap draw is one weight vector times one matrix.

* reaction rate of an arm = reactions / determinable events (``ambiguous``
  events are counted but are in neither numerator nor denominator);
* primary ``D``  = rate(F) - rate(C);
* depth-adjusted ``D_adj`` = ``D`` - slope(P) x (mean ratio of F events - mean
  ratio of C events), the slope being the OLS slope of reaction on ratio over the
  placebo events (the F set is deeper on average than the C set; this removes
  that depth difference under local linearity).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from . import config as C

ARM_COLS = ("n", "y", "x", "fn", "fs")
EXTRA_P = ("xy", "xx")


def columns() -> list[str]:
    cols = [f"{a}_{c}" for a in C.ARMS for c in ARM_COLS]
    cols += [f"P_{c}" for c in EXTRA_P]
    return cols


def cluster_matrix(events: pd.DataFrame, key: str) -> tuple[np.ndarray, list[str]]:
    """Per-cluster sums, one row per cluster that has at least one event."""

    cols = columns()
    if events.empty:
        return np.zeros((0, len(cols))), cols
    ev = events.copy()
    det = ev["outcome"] != "ambiguous"
    ev["y"] = (ev["outcome"] == "reaction").astype(float)
    ev["det"] = det.astype(float)
    ev["yd"] = ev["y"] * ev["det"]
    ev["x"] = ev["ratio"] * ev["det"]
    ev["xy"] = ev["ratio"] * ev["yd"]
    ev["xx"] = ev["ratio"] ** 2 * ev["det"]
    ev["fn"] = np.isfinite(ev["fwd_atr"]).astype(float)
    ev["fs"] = np.where(np.isfinite(ev["fwd_atr"]), ev["fwd_atr"], 0.0)
    out = pd.DataFrame(index=sorted(ev[key].unique()), dtype=float)
    for arm in C.ARMS:
        g = ev[ev["arm"] == arm].groupby(key)
        out[f"{arm}_n"] = g["det"].sum()
        out[f"{arm}_y"] = g["yd"].sum()
        out[f"{arm}_x"] = g["x"].sum()
        out[f"{arm}_fn"] = g["fn"].sum()
        out[f"{arm}_fs"] = g["fs"].sum()
        if arm == "P":
            out["P_xy"] = g["xy"].sum()
            out["P_xx"] = g["xx"].sum()
    out = out.fillna(0.0)
    return out[cols].to_numpy(dtype=float), cols


def _est(S: np.ndarray, cols: list[str]) -> dict[str, np.ndarray]:
    ix = {c: i for i, c in enumerate(cols)}

    def col(name: str) -> np.ndarray:
        return S[..., ix[name]]

    with np.errstate(divide="ignore", invalid="ignore"):
        rate = {a: col(f"{a}_y") / col(f"{a}_n") for a in C.ARMS}
        xbar = {a: col(f"{a}_x") / col(f"{a}_n") for a in C.ARMS}
        fwd = {a: col(f"{a}_fs") / col(f"{a}_fn") for a in C.ARMS}
        nP, xP, yP = col("P_n"), col("P_x"), col("P_y")
        slope = (nP * col("P_xy") - xP * yP) / (nP * col("P_xx") - xP**2)
        diff = rate["F"] - rate["C"]
        adj = diff - slope * (xbar["F"] - xbar["C"])
        out: dict[str, np.ndarray] = {
            "rate_F": rate["F"],
            "rate_C": rate["C"],
            "rate_P": rate["P"],
            "D": diff,
            "D_adj": adj,
            "slope_P": slope,
            "F_minus_P": rate["F"] - rate["P"],
            "xbar_F": xbar["F"],
            "xbar_C": xbar["C"],
            "fwd_F": fwd["F"],
            "fwd_C": fwd["C"],
            "fwd_diff": fwd["F"] - fwd["C"],
        }
    return out


def _clean(x: float) -> float | None:
    return float(x) if np.isfinite(x) else None


def bootstrap(
    events: pd.DataFrame,
    key: str,
    *,
    draws: int = C.BOOTSTRAP_DRAWS,
    seed: int = C.BOOTSTRAP_SEED,
    alpha: float = C.ALPHA,
    chunk: int = 200,
) -> dict[str, Any]:
    """Point estimates and percentile intervals, resampling whole clusters."""

    M, cols = cluster_matrix(events, key)
    n = M.shape[0]
    point = {k: _clean(v) for k, v in _est(M.sum(axis=0), cols).items()}
    res: dict[str, Any] = {"n_clusters_with_events": n, "point": point, "ci": {}}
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
        for k, v in _est(W @ M, cols).items():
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


def verdict(boot: dict[str, Any], n_legs: int) -> str:
    """Pre-registered rule for one timeframe."""

    if n_legs < C.MIN_CLUSTERS:
        return "INSUFFICIENT_SAMPLE"
    d = boot["ci"].get("D")
    a = boot["ci"].get("D_adj")
    if not d or d[0] is None or d[1] is None or not a or a[0] is None:
        return "INSUFFICIENT_SAMPLE"
    if d[0] > 0 and a[0] > 0:
        return "SUPPORTED"
    if d[1] < 0:
        return "OPPOSITE"
    if d[0] > -C.EQUIVALENCE_MARGIN and d[1] < C.EQUIVALENCE_MARGIN:
        return "NO_DIFFERENCE"
    return "INCONCLUSIVE"


def outcome_mix(events: pd.DataFrame) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for arm in C.ARMS:
        sub = events[events["arm"] == arm]
        out[arm] = {
            o: int((sub["outcome"] == o).sum())
            for o in ("reaction", "break", "none", "ambiguous")
        }
    return out


def per_ratio(events: pd.DataFrame) -> list[dict[str, Any]]:
    """Reaction rate per fixed ratio (F, C) and per 0.1-wide placebo ratio bin."""

    rows: list[dict[str, Any]] = []
    for arm, ratios in (("F", C.FIB), ("C", C.CONTROL)):
        for r in ratios:
            sub = events[(events["arm"] == arm) & np.isclose(events["ratio"], r)]
            rows.append(_row(arm, f"{r:g}", sub))
    p = events[events["arm"] == "P"]
    edges = np.round(np.arange(C.PLACEBO_LOW, C.PLACEBO_HIGH + 1e-9, 0.1), 10)
    for lo, hi in zip(edges[:-1], edges[1:], strict=True):
        last = hi >= C.PLACEBO_HIGH - 1e-9
        sel = (p["ratio"] >= lo) & ((p["ratio"] <= hi) if last else (p["ratio"] < hi))
        rows.append(_row("P", f"{lo:.1f}-{hi:.1f}", p[sel]))
    return rows


def _row(arm: str, label: str, sub: pd.DataFrame) -> dict[str, Any]:
    n_det = int((sub["outcome"] != "ambiguous").sum())
    react = int((sub["outcome"] == "reaction").sum())
    return {
        "arm": arm,
        "ratio": label,
        "events": int(len(sub)),
        "determinable": n_det,
        "reaction": react,
        "break": int((sub["outcome"] == "break").sum()),
        "none": int((sub["outcome"] == "none").sum()),
        "ambiguous": int((sub["outcome"] == "ambiguous").sum()),
        "rate": react / n_det if n_det else None,
    }


def analyze(events: pd.DataFrame, legs_by_tf: dict[str, int]) -> dict[str, Any]:
    """Everything a report needs for one window, per timeframe."""

    out: dict[str, Any] = {}
    for tf in C.TIMEFRAMES:
        ev = events[events["tf"] == tf]
        n_legs = int(legs_by_tf.get(tf, 0))
        main = bootstrap(ev, "leg_id")
        weekly = bootstrap(ev, "week")
        symbols = {}
        for sym in C.SYMBOLS:
            sub = ev[ev["symbol"] == sym]
            symbols[sym] = {
                "legs": int(sub["leg_id"].nunique()),
                "events": int(len(sub)),
                **bootstrap(sub, "leg_id"),
            }
        out[tf] = {
            "legs": n_legs,
            "events": int(len(ev)),
            "primary_leg_clustered": main,
            "robustness_week_clustered": weekly,
            "verdict": verdict(main, n_legs),
            "outcome_mix": outcome_mix(ev),
            "per_ratio": per_ratio(ev),
            "per_symbol": symbols,
        }
    return out

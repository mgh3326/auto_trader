"""Cluster sufficient statistics, bootstrap and the pre-registered verdict (hk 8862).

The unit of inference is the cluster, never the trade: a UTC week of formation (all
symbols of that week together; the decision) or the confirmed swing the set-up hangs
on (a "leg", a robustness check). Every statistic is a function of per-cluster sums,
so a bootstrap draw is one weight vector times one matrix.

Sets: ``E`` order blocks and ``C`` their matched control zones; ``ES``/``CS`` the
blocks that swept the prior swing low (and their controls); ``EC``/``CC`` the blocks
at the channel line (and their controls). Metrics are means per candidate (an
unfilled candidate is 0 R): net R, gross R, net R with invalidated boxes counted as
0 R, retest rate, stop rate, T1 rate.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from . import config as C

SETS = ("E", "C", "ES", "CS", "EC", "CC")
METRICS = ("n", "net", "gross", "inv0", "retest", "stop", "t1")
PAIRS = (("D", "E", "C"), ("DS", "ES", "CS"), ("DC", "EC", "CC"))  # name, arm, control
REPORT_METRICS = ("net", "gross", "inv0", "retest", "stop", "t1")


def columns() -> list[str]:
    return [f"{s}_{m}" for s in SETS for m in METRICS]


def _masks(rows: pd.DataFrame) -> dict[str, np.ndarray]:
    e = (rows["kind"] == "E").to_numpy()
    c = (rows["kind"] == "C").to_numpy()
    sw = rows["swept"].to_numpy(dtype=bool)
    ch = rows["at_channel"].to_numpy(dtype=bool)
    return {"E": e, "C": c, "ES": e & sw, "CS": c & sw, "EC": e & ch, "CC": c & ch}


def _values(rows: pd.DataFrame) -> dict[str, np.ndarray]:
    inval = rows["state"].to_numpy() == "invalidated"
    net = rows["net_R"].to_numpy(dtype=float)
    return {
        "n": np.ones(len(rows)),
        "net": net,
        "gross": rows["gross_R"].to_numpy(dtype=float),
        "inv0": np.where(inval, 0.0, net),
        "retest": rows["retest"].to_numpy(dtype=float),
        "stop": rows["stopped"].to_numpy(dtype=float),
        "t1": rows["t1"].to_numpy(dtype=float),
    }


def cluster_matrix(rows: pd.DataFrame, key: str) -> tuple[np.ndarray, list[str]]:
    """Per-cluster sums, one row per cluster that has at least one candidate."""

    cols = columns()
    if rows.empty:
        return np.zeros((0, len(cols))), cols
    codes, uniq = pd.factorize(rows[key], sort=True)
    out = np.zeros((len(uniq), len(cols)))
    masks, vals = _masks(rows), _values(rows)
    for si, s in enumerate(SETS):
        for mi, m in enumerate(METRICS):
            w = np.where(masks[s], vals[m], 0.0)
            out[:, si * len(METRICS) + mi] = np.bincount(
                codes, weights=w, minlength=len(uniq)
            )
    return out, cols


def _est(S: np.ndarray, cols: list[str]) -> dict[str, np.ndarray]:
    ix = {c: i for i, c in enumerate(cols)}
    out: dict[str, np.ndarray] = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for s in SETS:
            n = S[..., ix[f"{s}_n"]]
            out[f"{s}.n"] = n
            for m in REPORT_METRICS:
                out[f"{s}.{m}"] = S[..., ix[f"{s}_{m}"]] / n
        for name, arm, ctl in PAIRS:
            for m in REPORT_METRICS:
                out[f"{name}.{m}"] = out[f"{arm}.{m}"] - out[f"{ctl}.{m}"]
    return out


def _clean(x: float) -> float | None:
    return float(x) if np.isfinite(x) else None


def bootstrap(
    rows: pd.DataFrame,
    key: str,
    *,
    draws: int = C.BOOTSTRAP_DRAWS,
    seed: int = C.BOOTSTRAP_SEED,
    alpha: float = C.ALPHA,
    chunk: int = 200,
) -> dict[str, Any]:
    """Point estimates and percentile intervals, resampling whole clusters."""

    M, cols = cluster_matrix(rows, key)
    n = M.shape[0]
    point = {k: _clean(v) for k, v in _est(M.sum(axis=0), cols).items()}
    res: dict[str, Any] = {"n_clusters": n, "point": point, "ci": {}}
    if n == 0:
        res["ci"] = {k: [None, None] for k in point if not k.endswith(".n")}
        return res
    rng = np.random.default_rng(seed)
    pieces: dict[str, list[np.ndarray]] = {}
    probs = np.full(n, 1.0 / n)
    done = 0
    while done < draws:
        b = min(chunk, draws - done)
        W = rng.multinomial(n, probs, size=b).astype(float)
        for k, v in _est(W @ M, cols).items():
            if not k.endswith(".n"):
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


def verdict(boot: dict[str, Any], n_e: int, n_c: int) -> str:
    """Pre-registered rule for one timeframe: E minus control, net R per candidate."""

    if n_e < C.MIN_CANDIDATES or n_c < C.MIN_CANDIDATES:
        return "INSUFFICIENT_SAMPLE"
    d = boot["ci"].get("D.net")
    if not d or d[0] is None or d[1] is None:
        return "INSUFFICIENT_SAMPLE"
    if d[0] > 0:
        return "E_BETTER"
    if d[1] < 0:
        return "CONTROL_BETTER"
    if d[0] > -C.EQUIVALENCE_MARGIN_R and d[1] < C.EQUIVALENCE_MARGIN_R:
        return "NO_DIFFERENCE"
    return "INCONCLUSIVE"


# --------------------------------------------------------------------- tables
def _mean(x: pd.Series) -> float | None:
    return float(x.mean()) if len(x) else None


def arm_table(rows: pd.DataFrame) -> dict[str, Any]:
    """Descriptive numbers of one set of candidates (no inference)."""

    n = len(rows)
    filled = rows[rows["retest"]]
    inval = rows["state"] == "invalidated"
    out: dict[str, Any] = {
        "candidates": n,
        "retest_rate": _mean(rows["retest"].astype(float)),
        "deepest": {
            name: int((rows["deepest"] == k).sum())
            for k, name in enumerate(("none", "top", "mid", "bottom"))
        },
        "stop_rate": _mean(rows["stopped"].astype(float)),
        "t1_rate": _mean(rows["t1"].astype(float)),
        "net_R": _mean(rows["net_R"]),
        "gross_R": _mean(rows["gross_R"]),
        "net_R_invalidated_as_zero": _mean(rows["net_R"].where(~inval, 0.0)),
        "net_R_per_filled": _mean(filled["net_R"]),
        "filled": int(len(filled)),
        "exit_mix": {
            k: int(v) for k, v in rows["exit"].value_counts().sort_index().items()
        },
        "rule_state_mix": {
            k: int(v) for k, v in rows["state"].value_counts().sort_index().items()
        },
        "invalidated": int(inval.sum()),
        "ambiguous_1m": {
            "fill_and_stop_same_minute": int(rows["amb_fill_stop"].sum()),
            "fill_minute_reaches_target": int(rows["amb_fill_target"].sum()),
            "stop_and_target_same_minute": int(rows["amb_stop_target"].sum()),
            "target_and_new_stop_same_minute": int(rows["amb_t1_stop"].sum()),
        },
    }
    return out


def per_group(rows: pd.DataFrame, col: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for val, sub in rows.groupby(col):
        out[str(val)] = {
            k: arm_table(sub[sub["kind"] == k])["net_R"]
            if (sub["kind"] == k).any()
            else None
            for k in ("E", "C")
        } | {
            "n_E": int((sub["kind"] == "E").sum()),
            "n_C": int((sub["kind"] == "C").sum()),
        }
    return out


def analyze(rows: pd.DataFrame) -> dict[str, Any]:
    """Everything a report needs for one window, per timeframe."""

    out: dict[str, Any] = {}
    for tf in C.TIMEFRAMES:
        sub = rows[rows["tf"] == tf]
        e, ctl = sub[sub["kind"] == "E"], sub[sub["kind"] == "C"]
        week = bootstrap(sub, "week")
        leg = bootstrap(sub, "anchor")
        arms: dict[str, Any] = {}
        for name, mask_e, mask_c in (
            ("E", e, ctl),
            ("ES", e[e["swept"]], ctl[ctl["swept"]]),
            ("EC", e[e["at_channel"]], ctl[ctl["at_channel"]]),
        ):
            arms[name] = {"arm": arm_table(mask_e), "control": arm_table(mask_c)}
        out[tf] = {
            "candidates_E": len(e),
            "candidates_C": len(ctl),
            "primary_week_clustered": week,
            "robustness_leg_clustered": leg,
            "verdict": verdict(week, len(e), len(ctl)),
            "arms": arms,
            "by_symbol": per_group(sub, "symbol"),
            "by_direction": per_group(
                sub.assign(dir=sub["sign"].map({1: "bull", -1: "bear"})), "dir"
            ),
        }
    return out

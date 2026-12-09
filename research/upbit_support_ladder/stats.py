"""Cluster aggregation and paired cluster bootstrap (hk 8590).

The unit of inference is the cluster (co-moving drops of different coins are one
sample), never the event. A cluster's value for an arm is the equal-weight mean
of its member events' values.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from . import config as C
from .arms import ARMS, ArmRun
from .events import Cluster, Event

METRICS = ("net_1h", "net_24h", "deployed_24h", "filled_24h", "missed_24h")

PRIMARY_PAIRS = (("d", "a"), ("d", "b"), ("d", "c"))
PRIMARY_ALPHA = 0.05 / len(PRIMARY_PAIRS)  # Bonferroni, two-sided


def event_values(run: ArmRun) -> dict[str, float | None]:
    return {
        "net_1h": run.h1.net,
        "net_24h": run.h24.net,
        "deployed_24h": run.h24.deployed,
        "filled_24h": 1.0 if run.h24.n_filled > 0 else 0.0,
        "missed_24h": run.h24.missed,
        "worst_dd": run.worst_dd,
    }


def cluster_value(
    cluster: Cluster,
    results: dict[tuple[str, int], dict[str, ArmRun]],
    arm: str,
    metric: str,
) -> float | None:
    vals: list[float] = []
    for ev in cluster.members:
        v = event_values(results[(ev.market, ev.slot)][arm])[metric]
        if v is not None:
            vals.append(float(v))
    return float(np.mean(vals)) if vals else None


def bootstrap_diff(
    x: np.ndarray,
    y: np.ndarray,
    *,
    seed: int = C.BOOTSTRAP_SEED,
    draws: int = C.BOOTSTRAP_DRAWS,
    alpha: float = PRIMARY_ALPHA,
) -> dict[str, Any]:
    """Mean paired difference x - y over clusters with a percentile interval."""

    n = len(x)
    if n == 0 or len(y) != n:
        return {"n": n, "mean": None, "lo": None, "hi": None}
    diff = x - y
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(draws, n))
    means = diff[idx].mean(axis=1)
    lo, hi = np.quantile(means, [alpha / 2, 1 - alpha / 2])
    return {"n": n, "mean": float(diff.mean()), "lo": float(lo), "hi": float(hi)}


def verdict(boot: dict[str, dict[str, Any]], n_clusters: int) -> str:
    """Pre-registered rule: SUPPORTED / NOT_SUPPORTED / INCONCLUSIVE / INSUFFICIENT_SAMPLE."""

    if n_clusters < C.MIN_CLUSTERS:
        return "INSUFFICIENT_SAMPLE"
    rows = [boot[f"{x}-{y}"] for x, y in PRIMARY_PAIRS]
    if any(r["lo"] is None for r in rows):
        return "INSUFFICIENT_SAMPLE"
    if all(r["lo"] > 0 for r in rows):
        return "SUPPORTED"
    if any(r["hi"] < 0 for r in rows):
        return "NOT_SUPPORTED"
    return "INCONCLUSIVE"


def cluster_matrix(
    clusters: list[Cluster],
    results: dict[tuple[str, int], dict[str, ArmRun]],
    metric: str,
) -> dict[str, np.ndarray]:
    return {
        arm: np.array(
            [cluster_value(cl, results, arm, metric) or 0.0 for cl in clusters],
            dtype=float,
        )
        for arm in ARMS
    }


def primary(
    clusters: list[Cluster], results: dict[tuple[str, int], dict[str, ArmRun]]
) -> dict[str, Any]:
    mat = cluster_matrix(clusters, results, "net_24h")
    boot = {f"{x}-{y}": bootstrap_diff(mat[x], mat[y]) for x, y in PRIMARY_PAIRS}
    # secondary descriptive pairs, same interval, not part of the verdict
    for x, y in (("a", "c"), ("b", "c"), ("d", "c"), ("b", "a")):
        boot.setdefault(f"{x}-{y}", bootstrap_diff(mat[x], mat[y]))
    return {
        "n_clusters": len(clusters),
        "alpha_per_comparison": PRIMARY_ALPHA,
        "diffs": boot,
        "verdict": verdict(boot, len(clusters)),
        "means": {
            arm: float(mat[arm].mean()) if len(clusters) else None for arm in ARMS
        },
    }


def table(
    events: list[Event],
    clusters: list[Cluster],
    results: dict[tuple[str, int], dict[str, ArmRun]],
) -> dict[str, Any]:
    """Per-arm descriptive numbers for one set of events (cluster-level means)."""

    out: dict[str, Any] = {
        "n_events": len(events),
        "n_clusters": len(clusters),
        "arms": {},
    }
    for arm in ARMS:
        row: dict[str, Any] = {}
        for metric in ("net_1h", "net_24h", "deployed_24h", "filled_24h", "missed_24h"):
            vals = [
                v
                for cl in clusters
                if (v := cluster_value(cl, results, arm, metric)) is not None
            ]
            row[metric] = float(np.mean(vals)) if vals else None
        vals24 = [
            v
            for cl in clusters
            if (v := cluster_value(cl, results, arm, "net_24h")) is not None
        ]
        row["net_24h_median"] = float(np.median(vals24)) if vals24 else None
        dd = [
            e
            for ev in events
            if (e := event_values(results[(ev.market, ev.slot)][arm])["worst_dd"])
            is not None
        ]
        row["worst_dd_mean"] = float(np.mean(dd)) if dd else None
        row["worst_dd_min"] = float(np.min(dd)) if dd else None
        row["n_filled_events"] = len(dd)
        runs = [results[(ev.market, ev.slot)][arm] for ev in events]
        n = len(runs)
        row["fill_rate_events"] = len(dd) / n if n else None
        row["stopped_share"] = (
            sum(r.stop_minute is not None for r in runs) / n if n else None
        )
        row["halted_share"] = (
            sum(r.halt_slot is not None for r in runs) / n if n else None
        )
        row["mean_tranches_filled"] = (
            float(np.mean([r.h24.n_filled for r in runs])) if n else None
        )
        out["arms"][arm] = row
    return out

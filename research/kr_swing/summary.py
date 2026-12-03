"""Aggregate scored rows into the comparison tables (aggregates only)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from research.kr_swing.config import HORIZONS

COMPLETED = ("complete", "terminal_settled")


def _stat(values: pd.Series) -> tuple[float, float]:
    v = values.dropna().to_numpy(dtype=np.float64)
    if v.size == 0:
        return math.nan, math.nan
    return float(v.mean()), float(np.median(v))


def entry_table(rows: pd.DataFrame) -> dict[str, Any]:
    """Counts and unfilled rate for one (split, group) slice."""
    n = len(rows)
    status = rows["status"].value_counts()
    entered = int(status.get("entered", 0))
    unfilled = int(status.get("unfilled", 0))
    attempts = entered + unfilled
    return {
        "signals": n,
        "entries": entered,
        "unfilled": unfilled,
        "unfilled_rate": unfilled / attempts if attempts else math.nan,
        "no_entry_bar": int(status.get("no_entry_bar", 0)),
        "in_window_before_entry": int(status.get("in_window_before_entry", 0)),
        "distinct_listings": int(rows["listing_id"].nunique()),
        "distinct_sessions": int(rows["session"].nunique()),
        "prior_missing_mean": float(
            rows.loc[rows["prior_missing"] >= 0, "prior_missing"].mean()
        )
        if n
        else math.nan,
    }


def horizon_table(rows: pd.DataFrame) -> dict[int, dict[str, Any]]:
    """D+k net return over completed outcomes; in-window and unknown apart."""
    entered = rows[rows["status"] == "entered"]
    out: dict[int, dict[str, Any]] = {}
    for k in HORIZONS:
        state = entered[f"d{k}_state"]
        done = entered[state.isin(COMPLETED)]
        mean, median = _stat(done[f"d{k}"])
        out[k] = {
            "completed": int(len(done)),
            "mean": mean,
            "median": median,
            "win_rate": float((done[f"d{k}"] > 0).mean()) if len(done) else math.nan,
            "terminal_settled": int((state == "terminal_settled").sum()),
            "in_window": int((state == "in_window").sum()),
            "unknown": int((state == "unknown_close").sum()),
        }
    return out


def touch_table(rows: pd.DataFrame) -> dict[str, Any]:
    """OHLC-triggered first touch, MFE/MAE. Rates use complete 20-session windows."""
    entered = rows[rows["status"] == "entered"]
    complete = entered[entered["window_state"] == "complete"]
    counts = complete["touch"].value_counts()
    n = len(complete)

    def rate(key: str) -> float:
        return int(counts.get(key, 0)) / n if n else math.nan

    mfe_mean, mfe_median = _stat(complete["mfe"])
    mae_mean, mae_median = _stat(complete["mae"])
    keys = ("target", "stop", "unresolved", "unknown", "pending", "ended_no_touch")

    def split_touch(state: str) -> dict[str, int]:
        part = entered[entered["window_state"] == state]
        return {
            "entries": int(len(part)),
            **{k: int((part["touch"] == k).sum()) for k in keys},
        }

    return {
        "complete_windows": n,
        "target_first": rate("target"),
        "stop_first": rate("stop"),
        "unresolved_same_bar": rate("unresolved"),
        "no_touch": rate("none"),
        "unknown": rate("unknown"),
        "mfe_n": int(complete["mfe"].notna().sum()),
        "mfe_mean": mfe_mean,
        "mfe_median": mfe_median,
        "mae_mean": mae_mean,
        "mae_median": mae_median,
        "in_window": split_touch("in_window"),
        "ended": split_touch("ended"),
    }

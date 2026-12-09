"""The 2026-12-05 (KST) reproduction, read-only and descriptive (hk 8590).

Uses the frozen detector and arms unchanged; nothing here picks, tunes or
scores. The bars of the event day are read only here (never by the performance
loaders). Decisions in the gap between the test window and the event day are
included because their 24 h marks fall on the event day.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import config as C
from .events import cluster_events, in_window
from .run import _listing, epoch, evaluate, load_joined, manifest_sha


def _iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def _depth(panel) -> np.ndarray:
    h96 = (
        pd.Series(panel.s_high)
        .rolling(C.DROP_LOOKBACK, min_periods=C.DROP_LOOKBACK_MIN)
        .max()
        .shift(1)
        .to_numpy()
    )
    return (h96 - panel.s_close) / panel.atr_base, h96


def reproduction(perf_root: Path, repro_root: Path) -> dict[str, Any]:
    prep = load_joined(perf_root, repro_root)
    case_start, case_end = epoch(C.CASE_START), epoch(C.CASE_END)
    gap_start = epoch(C.TEST_END)

    strict_events = in_window(prep.events, case_start, case_end)
    strict_skips = [s for s in prep.skips if case_start <= s.t_decision < case_end]
    events = in_window(prep.events, gap_start, case_end)
    skips = [s for s in prep.skips if gap_start <= s.t_decision < case_end]
    results = evaluate(prep, events)
    clusters = cluster_events(events)

    profile: dict[str, Any] = {}
    for market, panel in prep.panels.items():
        depth, h96 = _depth(panel)
        idx = [
            i
            for i in range(panel.n_slots)
            if case_start <= panel.slot_end(i) < case_end
        ]
        window = np.array([depth[i] for i in idx])
        k = int(np.nanargmax(window))
        i = idx[k]
        prior = sorted(
            [
                (e.t_decision, "event", e.slot)
                for e in prep.events
                if e.market == market and e.t_decision < case_start
            ]
            + [
                (s.t_decision, "skip:" + s.reason, s.slot)
                for s in prep.skips
                if s.market == market and s.t_decision < case_start
            ]
        )
        last = prior[-1] if prior else None
        since = None
        if last is not None:
            seg = depth[last[2] + 1 : idx[0]]
            seg = seg[~np.isnan(seg)]
            since = float(seg.min()) if len(seg) else None
        profile[market] = {
            "max_depth_atr": round(float(window[k]), 2),
            "at_utc": _iso(panel.slot_end(i)),
            "drop_from_24h_high_pct": round(
                float((h96[i] - panel.s_close[i]) / h96[i] * 100), 2
            ),
            "close": float(panel.s_close[i]),
            "high_24h": float(h96[i]),
            "day_low": float(np.nanmin(panel.s_low[idx])),
            "atr_base": round(float(panel.atr_base[i]), 4),
            "last_trigger_before_day": None
            if last is None
            else {"at_utc": _iso(last[0]), "kind": last[1]},
            "min_depth_since_that_trigger": None if since is None else round(since, 2),
        }
    return {
        "strict": {
            "window": [C.CASE_START, C.CASE_END],
            "n_events": len(strict_events),
            "skipped": [
                {
                    "market": s.market,
                    "t": _iso(s.t_decision),
                    "regime": s.regime,
                    "reason": s.reason,
                }
                for s in strict_skips
            ],
        },
        "extended": {
            "window": [C.TEST_END, C.CASE_END],
            "n_events": len(events),
            "events": _listing(events, results, clusters, prep.panels),
            "skipped": [
                {
                    "market": s.market,
                    "t": _iso(s.t_decision),
                    "regime": s.regime,
                    "reason": s.reason,
                }
                for s in skips
            ],
        },
        "depth_profile": profile,
        "d_trigger": C.D_TRIGGER,
        "d_rearm": C.D_REARM,
        "dataset_perf_sha256": manifest_sha(perf_root),
        "dataset_repro_sha256": manifest_sha(repro_root),
    }

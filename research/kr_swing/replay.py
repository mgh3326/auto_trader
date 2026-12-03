"""One split of the replay: signals, the four groups, scored outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from research.kr_boosting.panel import Panel
from research.kr_swing.outcomes import score_signal
from research.kr_swing.signals import build_groups, compute_features

ROW_COLUMNS = (
    "status", "reason", "entry", "close_signal", "d1", "d1_state", "d5", "d5_state",
    "d20", "d20_state", "touch", "window_state", "unknown_bars", "mfe", "mae",
    "group", "split", "symbol", "listing_id", "session", "prior_missing",
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class SplitResult:
    name: str
    start: date
    end: date
    first_session: date
    last_session: date
    n_sessions: int
    rows: pd.DataFrame
    meta: dict[str, int]


def session_bounds(calendar: list[date], start: date, end: date) -> tuple[int, int]:
    """Indices of the first session >= ``start`` and the last session <= ``end``."""
    inside = [k for k, d in enumerate(calendar) if start <= d <= end]
    if not inside:
        raise ValueError(f"no session in {start}..{end}")
    return inside[0], inside[-1]


def evaluate_split(panel: Panel, name: str, start: date, end: date) -> SplitResult:
    first_j, e_end = session_bounds(panel.calendar, start, end)
    feats = compute_features(panel)
    groups, meta = build_groups(feats, first_j, e_end)
    records: list[dict[str, object]] = []
    for group, pairs in groups.items():
        for i, j in pairs:
            row = score_signal(panel, int(i), int(j), e_end)
            row.update(
                group=group,
                split=name,
                symbol=panel.symbols[int(i)],
                listing_id=panel.listing_ids[int(i)],
                session=panel.calendar[int(j)],
                prior_missing=int(200 - feats.prior_high_known[i, j])
                if np.isfinite(feats.prior_high_known[i, j])
                else -1,
            )
            records.append(row)
    rows = pd.DataFrame.from_records(records, columns=ROW_COLUMNS)
    return SplitResult(
        name=name,
        start=start,
        end=end,
        first_session=panel.calendar[first_j],
        last_session=panel.calendar[e_end],
        n_sessions=e_end - first_j + 1,
        rows=rows,
        meta=meta,
    )

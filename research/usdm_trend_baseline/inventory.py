"""Gap inventory for the archive window (read-only; no returns are computed).

Lists, for each symbol and series, the missing hourly runs the fail-closed
loader would refuse, and the funding settlement gaps. It exists so a window
decision can be traced to the archive facts it rests on.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from research.binance_archive.reader import (
    read_um_funding,
    read_um_klines_1h,
    read_um_mark_klines_1h,
)

from .constants import FUNDING_MAX_GAP_HOURS, HOUR_MS, SYMBOLS
from .data import _ms, expected_hours


def _runs(missing: list[int]) -> list[tuple[int, int]]:
    if not missing:
        return []
    runs: list[tuple[int, int]] = []
    first = previous = missing[0]
    for value in missing[1:]:
        if value - previous == HOUR_MS:
            previous = value
            continue
        runs.append((first, previous))
        first = previous = value
    runs.append((first, previous))
    return runs


def _iso_hour(ms: int) -> str:
    return pd.Timestamp(ms, unit="ms", tz="UTC").strftime("%Y-%m-%dT%H:00Z")


def inventory(root: Path, start: date, end: date) -> dict[str, object]:
    expected = expected_hours(start, end)
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC")
    per_symbol: dict[str, object] = {}
    for symbol in SYMBOLS:
        entry: dict[str, object] = {}
        for label, reader in (
            ("trade_klines_1h", read_um_klines_1h),
            ("mark_klines_1h", read_um_mark_klines_1h),
        ):
            frame = reader(root, symbol, start_ts, end_ts)
            have = set(_ms(frame["open_time"]).tolist()) if len(frame) else set()
            missing = [int(x) for x in expected.tolist() if x not in have]
            entry[label] = {
                "missing_hours": len(missing),
                "runs": [
                    {"from": _iso_hour(a), "to": _iso_hour(b)}
                    for a, b in _runs(missing)
                ],
            }
        funding = read_um_funding(root, symbol, start_ts, end_ts)
        raw = (
            _ms(funding["calc_time"]) if len(funding) else np.array([], dtype=np.int64)
        )
        residual = (raw % HOUR_MS).astype(np.int64)
        residual = np.where(residual > HOUR_MS // 2, residual - HOUR_MS, residual)
        snapped = np.round(raw / HOUR_MS).astype(np.int64) * HOUR_MS
        gaps = np.diff(snapped) / HOUR_MS if len(snapped) > 1 else np.array([])
        entry["funding"] = {
            "settlements": int(len(raw)),
            "max_jitter_ms": int(np.max(np.abs(residual))) if len(raw) else None,
            "gaps_over_max": [
                {"after": _iso_hour(int(snapped[i])), "hours": float(gaps[i])}
                for i in range(len(gaps))
                if gaps[i] > FUNDING_MAX_GAP_HOURS
            ],
        }
        per_symbol[symbol] = entry
    return {
        "window": {"start": start.isoformat(), "end_exclusive": end.isoformat()},
        "symbols": per_symbol,
    }


def daily_complete_runs(
    root: Path, start: date, end: date
) -> list[dict[str, str | int]]:
    """UTC-day runs where every symbol has complete trade, mark and funding data."""
    expected = expected_hours(start, end)
    days = len(expected) // 24
    complete = np.ones(days, dtype=bool)
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC")
    for symbol in SYMBOLS:
        for reader in (read_um_klines_1h, read_um_mark_klines_1h):
            frame = reader(root, symbol, start_ts, end_ts)
            have = np.zeros(len(expected), dtype=bool)
            if len(frame):
                have[np.searchsorted(expected, _ms(frame["open_time"]))] = True
            complete &= have.reshape(days, 24).all(axis=1)
        funding = read_um_funding(root, symbol, start_ts, end_ts)
        present = np.zeros(days, dtype=bool)
        if len(funding):
            present[(_ms(funding["calc_time"]) - expected[0]) // (24 * HOUR_MS)] = True
        complete &= present
    runs: list[dict[str, str | int]] = []
    open_at: int | None = None
    for index, value in enumerate([*complete.tolist(), False]):
        if value and open_at is None:
            open_at = index
        elif not value and open_at is not None:
            runs.append(
                {
                    "from": (start + timedelta(days=open_at)).isoformat(),
                    "to": (start + timedelta(days=index - 1)).isoformat(),
                    "days": index - open_at,
                }
            )
            open_at = None
    return runs

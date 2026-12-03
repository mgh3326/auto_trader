"""Synthetic panel builder for the kr_swing tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from research.kr_boosting.panel import Panel, build_panel

START = date(2020, 1, 1)
KST = ZoneInfo("Asia/Seoul")


def calendar(n: int, start: date = START) -> list[date]:
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def listing_rows(
    symbol: str,
    days: list[date],
    *,
    close,
    high=None,
    low=None,
    open_=None,
    volume=None,
    state=None,
    terminal_at: int | None = None,
    market: str = "KOSPI",
) -> list[dict]:
    """One listing; each series is a callable ``(index) -> value`` or a list."""

    def at(series, k, default):
        if series is None:
            return default
        if isinstance(series, (list, tuple)):
            return series[k]
        return series(k) if callable(series) else series

    rows = []
    stop = len(days) if terminal_at is None else terminal_at + 1
    for k in range(stop):
        c = float(at(close, k, 100.0))
        st = at(state, k, "valid")
        known = st == "valid"
        rows.append(
            {
                "symbol": symbol,
                "listing_id": f"{symbol}#0",
                "market": market,
                "session": days[k],
                "session_state": st,
                "open": float(at(open_, k, c)) if known else None,
                "high": float(at(high, k, c)) if known else None,
                "low": float(at(low, k, c)) if known else None,
                "close": None if st == "invalid_ohlc" else c,
                "volume": float(at(volume, k, 1_000_000.0)) if known else None,
                "available_at": datetime(
                    days[k].year, days[k].month, days[k].day, 7, tzinfo=UTC
                ),
                "is_terminal_session": terminal_at is not None and k == terminal_at,
                "terminal_outcome": "statutory_cause"
                if terminal_at is not None and k == terminal_at
                else None,
                "payout_semantics": None,
                # The export's rule: delist_date 00:00 KST, i.e. the next
                # session's day start (15:00 UTC of the previous calendar day).
                "terminal_available_at": datetime(
                    days[k + 1].year, days[k + 1].month, days[k + 1].day, tzinfo=KST
                )
                if terminal_at is not None and k == terminal_at and k + 1 < len(days)
                else None,
            }
        )
    return rows


def panel_of(*listings: list[dict]) -> Panel:
    rows = pd.DataFrame([r for rows in listings for r in rows])
    return build_panel(rows)


def write_export(root, listings: list[list[dict]]):
    """A tiny export directory with the manifest shape ``verify_export`` reads."""
    import hashlib
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    root.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame([r for rows in listings for r in rows])
    frame["session"] = pd.to_datetime(frame["session"]).dt.date
    table = pa.Table.from_pandas(frame, preserve_index=False)
    path = root / "kr_daily_causal.v1.parquet"
    pq.write_table(table, path)
    parquet_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = root / "manifest.json"
    manifest.write_text(
        json.dumps(
            {"files": {"kr_daily_causal": {"sha256": parquet_sha, "rows": len(frame)}}}
        )
    )
    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    return {
        "dataset_parquet_sha256_kr": parquet_sha,
        "dataset_manifest_sha256_kr": manifest_sha,
    }

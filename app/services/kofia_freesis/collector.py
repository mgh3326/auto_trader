"""Fetch, parse and (optionally) store FreeSIS series (hk 8200).

Per series: fetch every window (paced), parse, and only then write once. A failed window
fails the whole series (nothing of it is written, nothing is zero-filled); the other
series still run. Reports are JSON-safe and carry error kinds, never provider text.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.services.kofia_freesis.client import FreesisClient, FreesisError
from app.services.kofia_freesis.parse import ParsedRows, parse_rows
from app.services.kofia_freesis.series import SeriesSpec

WINDOW_DAYS = 366
# A window this long always contains trading days, so zero parsed rows means the
# request shape stopped working, not a quiet market.
MIN_EXPECT_ROW_DAYS = 10
KIND_NO_ROWS = "no_rows"

WriteRows = Callable[[SeriesSpec, list[dict[str, Any]]], Awaitable[int]]


def plan_windows(start: date, end: date) -> list[tuple[date, date]]:
    """Split ``[start, end]`` into consecutive windows of at most ``WINDOW_DAYS`` days."""
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=WINDOW_DAYS - 1), end)
        windows.append((cursor, window_end))
        cursor = window_end + timedelta(days=1)
    return windows


def _json_row(row: dict[str, Any]) -> dict[str, Any]:
    """A JSON-safe copy of a parsed row: dates as ISO, decimals as exact strings."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key == "first_received_at":
            continue
        if isinstance(value, date):
            out[key] = value.isoformat()
        elif isinstance(value, Decimal):
            out[key] = str(value)
        else:
            out[key] = value
    return out


async def collect_series(
    *,
    client: FreesisClient,
    spec: SeriesSpec,
    start: date,
    end: date,
    sample: int = 3,
    write: WriteRows | None = None,
) -> dict[str, Any]:
    start = max(start, spec.history_start)
    report: dict[str, Any] = {
        "series": spec.name,
        "service_id": spec.service_id,
        "label": spec.label,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "status": "ok",
    }
    if start > end:
        report.update(windows=0, requests=0, rows_parsed=0, note="range_before_start")
        return report
    windows = plan_windows(start, end)
    parsed = ParsedRows()
    byte_count = 0
    requests = 0
    try:
        for window_start, window_end in windows:
            requests += 1
            fetched = await client.fetch_window(spec, window_start, window_end)
            byte_count += fetched.byte_count
            window_rows = parse_rows(
                spec, fetched.payload, received_at=fetched.received_at
            )
            # Judged per window: rows in another window must not hide an empty one.
            if (
                not window_rows.rows
                and (window_end - window_start).days + 1 >= MIN_EXPECT_ROW_DAYS
            ):
                raise FreesisError(KIND_NO_ROWS)
            parsed.merge(window_rows)
    except FreesisError as exc:
        report.update(
            status="failed",
            windows=len(windows),
            requests=requests,
            error={"kind": exc.kind, "http_status": exc.status_code},
        )
        return report

    rows = sorted(parsed.rows, key=lambda r: r["trade_date"])
    report.update(
        windows=len(windows),
        requests=requests,
        bytes=byte_count,
        rows_parsed=len(rows),
        first_date=rows[0]["trade_date"].isoformat() if rows else None,
        last_date=rows[-1]["trade_date"].isoformat() if rows else None,
        summary_rows_skipped=parsed.summary_rows_skipped,
        before_history_start_skipped=parsed.before_history_start_skipped,
        rejected=dict(sorted(parsed.rejected.items())),
        null_cells=dict(sorted(parsed.null_cells.items())),
        sample=[_json_row(row) for row in rows[-sample:]] if sample > 0 else [],
    )
    if write is not None:
        try:
            report["inserted"] = await write(spec, rows)
        except Exception as exc:
            report.update(
                status="failed",
                error={"kind": "write_failed", "exception": type(exc).__name__},
            )
    return report


async def collect(
    *,
    client: FreesisClient,
    specs: Sequence[SeriesSpec],
    start: date | None,
    end: date,
    sample: int = 3,
    write: WriteRows | None = None,
) -> dict[str, Any]:
    """Run each series; ``start=None`` means the whole documented history of each."""
    reports = []
    for spec in specs:
        series_start = spec.history_start if start is None else start
        reports.append(
            await collect_series(
                client=client,
                spec=spec,
                start=series_start,
                end=end,
                sample=sample,
                write=write,
            )
        )
    failed = [r["series"] for r in reports if r["status"] != "ok"]
    return {
        "series": reports,
        "failed": failed,
        "mode": "commit" if write else "dry-run",
    }

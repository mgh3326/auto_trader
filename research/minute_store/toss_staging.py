"""Toss phase-2 KR staging parquet -> kr_minute_bars (source TOSS, venue COMBINED).

The staging feed is one combined KRX+NXT stream: every row is loaded with venue
``COMBINED`` and ``venue_pure=false`` from the NXT launch (2025-03-04). Toss
``time_utc`` is the bar END; the table stores the bar START (``end - 1 min``).
``value`` is synthetic close*volume (``value_basis``), ``is_padding`` is kept,
never dropped. One symbol = one resumable unit.
"""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa

from research.toss_phase2 import read as staging

from .db import Store
from .loading import BATCH_ROWS, LoaderRefused, LoadReport

CORPUS = "toss-phase2-staging"
SOURCE = "TOSS"
VENUE = "COMBINED"
VALUE_BASIS = "CLOSE_X_VOLUME_SYNTHETIC"
NXT_LAUNCH = date(2025, 3, 4)  # rows from this KST date on are not venue-pure


def batch_rows(table: pa.Table, *, batch_id: str) -> list[tuple[Any, ...]]:
    """Rows in ``KR_COLUMNS`` order from a ``read_symbol`` table."""
    sessions = table.column("session_date_kst").to_pylist()
    count = table.num_rows
    return list(
        zip(
            [VENUE] * count,
            table.column("symbol").to_pylist(),
            table.column("bar_start_utc").to_pylist(),
            sessions,
            table.column("open").to_pylist(),
            table.column("high").to_pylist(),
            table.column("low").to_pylist(),
            table.column("close").to_pylist(),
            table.column("volume").to_pylist(),
            table.column("value").to_pylist(),
            [None] * count,  # value_reason: value is always present
            [VALUE_BASIS] * count,
            table.column("session_segment").to_pylist(),
            [SOURCE] * count,
            [None] * count,  # adjustment: not stated by the staging feed
            table.column("is_padding").to_pylist(),
            [s < NXT_LAUNCH for s in sessions],
            [batch_id] * count,
            table.column("retrieved_at").to_pylist(),
            strict=True,
        )
    )


def _window_check(table: pa.Table, manifest: dict[str, Any]) -> None:
    window = manifest.get("window") or {}
    start = (
        date.fromisoformat(window["start_date"]) if window.get("start_date") else None
    )
    end = date.fromisoformat(window["end_date"]) if window.get("end_date") else None
    for day in set(table.column("session_date_kst").to_pylist()):
        if (start and day < start) or (end and day > end):
            raise ValueError(f"session_date_kst {day} outside manifest window")


async def load_toss_staging(
    store: Store,
    root: Path,
    *,
    symbols: list[str] | None = None,
    limit_symbols: int | None = None,
) -> LoadReport:
    root = Path(root)
    try:
        manifest = staging.staging_manifest(root)
        universe = staging.symbol_universe(root)
    except Exception as exc:  # noqa: BLE001 - contract errors from the reader
        raise LoaderRefused(f"staging contract: {exc}") from exc
    if symbols:
        unknown = sorted(set(symbols) - set(universe))
        if unknown:
            raise LoaderRefused(f"symbols not in staging: {unknown}")
        targets = sorted(symbols)
    else:
        targets = universe
    batch_id = f"backfill-load-{CORPUS}-{str(manifest['batch_id'])[:24]}-{uuid.uuid4().hex[:6]}"
    done = await store.loaded_files(CORPUS)
    report = LoadReport(corpus=CORPUS, files_total=len(targets))
    attempted = 0

    for symbol in targets:
        key = f"symbol={symbol}"
        if key in done:
            report.files_skipped_resume += 1
            continue
        if limit_symbols is not None and attempted >= limit_symbols:
            break
        attempted += 1
        rows_expected = rows_read = rows_inserted = 0
        try:
            rows_expected = sum(
                f.row_count for f in staging.iter_fragments(root, symbol)
            )
            table = staging.read_symbol(root, symbol, padding="keep")
            _window_check(table, manifest)
            rows_read = table.num_rows
            if rows_read > rows_expected:
                raise ValueError(
                    f"rows_read {rows_read} > fragment footers {rows_expected}"
                )
            for offset in range(0, rows_read, BATCH_ROWS):
                rows = batch_rows(table.slice(offset, BATCH_ROWS), batch_id=batch_id)
                rows_inserted += await store.load_batch("kr_minute_bars", rows)
        except Exception as exc:  # noqa: BLE001 - recorded per symbol, run continues
            report.files_error += 1
            reason = f"{type(exc).__name__}: {str(exc)[:200]}"
            report.errors.append({"file": key, "reason": reason})
            await store.record_load(
                _record(
                    key,
                    "error",
                    rows_expected,
                    rows_read,
                    rows_inserted,
                    reason,
                    batch_id,
                )
            )
            continue
        dropped = rows_expected - rows_read
        report.files_done += 1
        report.rows_read += rows_read
        report.rows_inserted += rows_inserted
        await store.record_load(
            _record(
                key,
                "done",
                rows_expected,
                rows_read,
                rows_inserted,
                f"duplicates_dropped={dropped}",
                batch_id,
            )
        )

    declared = manifest.get("symbol_count")
    report.checks["manifest_symbols"] = {
        "declared_symbol_count": declared,
        "symbols_on_disk": len(universe),
        "ok": declared == len(universe),
        "state": "compared" if declared is not None else "manifest_has_no_symbol_count",
    }
    return report


def _record(
    key: str,
    status: str,
    expected: int,
    read: int,
    inserted: int,
    reason: str | None,
    batch_id: str,
) -> dict[str, Any]:
    return {
        "corpus": CORPUS,
        "file_key": key,
        "target_table": "kr_minute_bars",
        "status": status,
        "rows_expected": expected,
        "rows_read": read,
        "rows_inserted": inserted,
        "reason": reason,
        "batch_id": batch_id,
    }

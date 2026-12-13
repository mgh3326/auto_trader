"""us-intraday-corpus-v1 (Alpaca SIP 1Min) -> us_minute_bars.

Reads ONLY ``<root>/dataset/freq=<freq>/``. The sealed holdout is never opened:
a path with a ``holdout`` component, or any row whose session_date lies in the
corpus holdout window, aborts the load (unsealing is not a code path here).
One parquet file = one resumable unit, recorded in ``load_manifest``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from research.us_intraday_corpus import config as corpus_config

from .db import Store
from .loading import BATCH_ROWS, LoaderRefused, LoadReport
from .segments import us_segments

CORPUS = "us-intraday-corpus-v1"
SOURCE = "ALPACA"
VENUE = "SIP"
REQUIRED = (
    "symbol",
    "ts_utc",
    "session_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "trade_count",
    "vwap",
)


def _refuse_holdout(path: Path) -> None:
    if any(part.lower() == "holdout" for part in path.resolve().parts):
        raise LoaderRefused(f"{path} is inside a sealed holdout directory")


def dataset_files(root: Path, freq: str) -> list[Path]:
    base = root / "dataset" / f"freq={freq}"
    _refuse_holdout(base)
    if not base.is_dir():
        raise LoaderRefused(f"no exploration data at {base}")
    return sorted(base.rglob("*.parquet"))


def corpus_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LoaderRefused(f"unreadable corpus manifest {path}") from exc
    if manifest.get("corpus_id") != CORPUS:
        raise LoaderRefused(f"{path} is not {CORPUS}")
    return manifest


def expected_rows(manifest: dict[str, Any], freq: str) -> int | None:
    """Exploration rows the sealed manifest declares for this frequency."""
    for phase in manifest.get("phases", []):
        if phase.get("timeframe") == freq:
            return int(phase["rows_exploration"])
    return None


def _session_dates(table: pa.Table) -> pa.ChunkedArray:
    column = table.column("session_date")
    if pa.types.is_string(column.type):
        return pc.cast(column, pa.date32())
    return column


def _guard_dates(table: pa.Table, path: Path) -> None:
    dates = pc.min_max(_session_dates(table))
    for bound in (dates["min"].as_py(), dates["max"].as_py()):
        if bound is not None and corpus_config.is_holdout_date(bound):
            raise LoaderRefused(f"{path.name} holds holdout session_date {bound}")


def batch_rows(
    table: pa.Table, *, batch_id: str, fetched_at: datetime
) -> list[tuple[Any, ...]]:
    """Rows in ``US_COLUMNS`` order."""
    missing = set(REQUIRED) - set(table.column_names)
    if missing:
        raise ValueError(f"missing columns: {sorted(missing)}")
    session_date = _session_dates(table)
    times = table.column("ts_utc").to_pylist()
    segments = us_segments(times)
    return list(
        zip(
            [VENUE] * table.num_rows,
            table.column("symbol").to_pylist(),
            times,
            session_date.to_pylist(),
            table.column("open").to_pylist(),
            table.column("high").to_pylist(),
            table.column("low").to_pylist(),
            table.column("close").to_pylist(),
            [float(v) for v in table.column("volume").to_pylist()],
            table.column("trade_count").to_pylist(),
            table.column("vwap").to_pylist(),
            segments,
            [SOURCE] * table.num_rows,
            [batch_id] * table.num_rows,
            [fetched_at] * table.num_rows,
            strict=True,
        )
    )


def _batches(path: Path) -> Iterator[pa.Table]:
    parquet = pq.ParquetFile(path)
    try:
        for batch in parquet.iter_batches(batch_size=BATCH_ROWS):
            yield pa.Table.from_batches([batch])
    finally:
        parquet.close()


async def load_us_corpus(
    store: Store,
    root: Path,
    *,
    freq: str = "1m",
    limit_files: int | None = None,
) -> LoadReport:
    root = Path(root)
    manifest = corpus_manifest(root)
    generated = manifest.get("generated_at")
    if not generated:
        raise LoaderRefused("corpus manifest has no generated_at")
    fetched_at = datetime.fromisoformat(str(generated).replace("Z", "+00:00"))
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=UTC)
    files = dataset_files(root, freq)
    batch_id = f"backfill-load-{CORPUS}-{uuid.uuid4().hex[:8]}"
    done = await store.loaded_files(CORPUS)
    report = LoadReport(corpus=CORPUS, files_total=len(files))
    attempted = 0

    for path in files:
        key = str(path.relative_to(root))
        if key in done:
            report.files_skipped_resume += 1
            continue
        if limit_files is not None and attempted >= limit_files:
            break
        attempted += 1
        footer = pq.ParquetFile(path)
        rows_expected = footer.metadata.num_rows
        footer.close()
        rows_read = rows_inserted = 0
        try:
            for table in _batches(path):
                _guard_dates(table, path)
                rows = batch_rows(table, batch_id=batch_id, fetched_at=fetched_at)
                rows_read += len(rows)
                rows_inserted += await store.load_batch("us_minute_bars", rows)
            if rows_read != rows_expected:
                raise ValueError(f"rows_read {rows_read} != footer {rows_expected}")
        except LoaderRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded per file, run continues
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
        report.files_done += 1
        report.rows_read += rows_read
        report.rows_inserted += rows_inserted
        await store.record_load(
            _record(
                key, "done", rows_expected, rows_read, rows_inserted, None, batch_id
            )
        )

    report.checks["manifest_rows"] = await _manifest_check(
        store, manifest, freq, len(files)
    )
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
        "target_table": "us_minute_bars",
        "status": status,
        "rows_expected": expected,
        "rows_read": read,
        "rows_inserted": inserted,
        "reason": reason,
        "batch_id": batch_id,
    }


async def _manifest_check(
    store: Store, manifest: dict[str, Any], freq: str, files_total: int
) -> dict[str, Any]:
    """Loaded rows vs the sealed manifest's ``rows_exploration`` (full loads only)."""
    declared = expected_rows(manifest, freq)
    files_done, rows_done = await store.load_totals(CORPUS)
    check: dict[str, Any] = {
        "declared_rows_exploration": declared,
        "files_done": files_done,
        "files_total": files_total,
        "rows_done": rows_done,
    }
    if declared is None:
        check.update(ok=False, state="manifest_has_no_rows_for_freq")
    elif files_done < files_total:
        check.update(ok=True, state="partial_load_not_compared")
    else:
        check.update(ok=rows_done == declared, state="compared")
    return check

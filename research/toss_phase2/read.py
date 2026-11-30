"""Offline reader for the Toss Phase-2 combined-KRX/NXT staging corpus.

The staging artifact is read-only Parquet under ``data/symbol=<code>/``.  This
module never opens a database, never calls a broker and never issues HTTP; it
validates every page against :mod:`research.toss_phase2.contract` and exposes
the corpus in the shape a replay needs.

Three facts the reader makes explicit instead of hiding:

* ``time_utc`` is the Toss **bar END** (hk 1086).  ``bar_start_utc`` is derived
  as ``time_utc - 1 minute`` and is the label to join against
  ``research.kr_candles_1m``/KIS minute bars, which store bar starts.
* a row with ``is_padding=true`` is a provider volume-zero placeholder, not a
  coverage gap.  ``padding="drop"`` (the default) removes it.
* ``session_segment`` is a KST time-of-day label only (``NXT_PRE``,
  ``KRX_REGULAR``, ``NXT_POST``).  It never asserts an execution venue: Toss
  combines KRX and NXT activity for NXT-eligible names, and the corpus has no
  venue column.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from research.toss_phase2.contract import (
    BAR_INTERVAL_TICKS,
    KST,
    REQUIRED_COLUMNS,
    SOURCE,
    STAGING_CONTRACT,
    VALUE_SEMANTICS,
    StagingContractError,
    validate_batch,
)

PaddingMode = Literal["drop", "keep", "only"]
PADDING_MODES: frozenset[str] = frozenset({"drop", "keep", "only"})
BAR_START_COLUMN = "bar_start_utc"


@dataclass(frozen=True)
class Fragment:
    """One staged Parquet page and the cursors recorded in its metadata."""

    path: Path
    relative_path: str
    lower_bound_utc: datetime | None  # exclusive: next_before (None = unbounded)
    upper_bound_utc: datetime | None  # inclusive: request_before (None = unbounded)
    row_count: int


def _read_json(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StagingContractError(f"unreadable_json:{path.name}") from exc
    if not isinstance(payload, dict):
        raise StagingContractError(f"invalid_json_object:{path.name}")
    return payload


def staging_manifest(root: Path) -> dict[str, object]:
    """Return the staging manifest after checking its artifact contract."""

    root = Path(root)
    payload = _read_json(root / "manifest.json")
    if payload.get("artifact_state") != STAGING_CONTRACT:
        raise StagingContractError("unexpected_staging_manifest_contract")
    batch_id = payload.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        raise StagingContractError("missing_staging_batch_id")
    return payload


def symbol_universe(root: Path) -> list[str]:
    """Sorted symbols that actually have staged pages on disk."""

    data = Path(root) / "data"
    if not data.is_dir():
        raise StagingContractError("missing_data_directory")
    symbols = []
    for child in data.iterdir():
        if child.is_dir() and child.name.startswith("symbol="):
            symbol = child.name.removeprefix("symbol=")
            if not symbol:
                raise StagingContractError("empty_symbol_partition")
            symbols.append(symbol)
    return sorted(symbols)


def _metadata_text(metadata: dict[bytes, bytes], key: str, path: Path) -> str:
    raw = metadata.get(key.encode())
    if raw is None:
        raise StagingContractError(f"missing_parquet_metadata:{key}:{path.name}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StagingContractError(
            f"invalid_parquet_metadata:{key}:{path.name}"
        ) from exc


def _parse_bound(raw: str, *, key: str, path: Path) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StagingContractError(f"invalid_cursor:{key}:{path.name}") from exc
    if parsed.tzinfo is None:
        raise StagingContractError(f"naive_cursor:{key}:{path.name}")
    return parsed.astimezone(UTC)


def _require_aware(value: datetime | None, *, name: str) -> datetime | None:
    """Reject a naive window bound instead of silently using host local time."""

    if value is None:
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def fragment_header(
    path: Path,
    *,
    expected_batch_id: str,
    expected_symbol: str,
) -> Fragment:
    """Read one page header and check the frozen metadata contract."""

    path = Path(path)
    parquet = pq.ParquetFile(path)
    try:
        metadata = parquet.metadata.metadata or {}
        if _metadata_text(metadata, "artifact_state", path) != STAGING_CONTRACT:
            raise StagingContractError(f"unexpected_artifact_state:{path.name}")
        if _metadata_text(metadata, "source", path) != SOURCE:
            raise StagingContractError(f"unexpected_fragment_source:{path.name}")
        if _metadata_text(metadata, "value_semantics", path) != VALUE_SEMANTICS:
            raise StagingContractError(f"unexpected_value_semantics:{path.name}")
        if _metadata_text(metadata, "batch_id", path) != expected_batch_id:
            raise StagingContractError(f"batch_id_mismatch:{path.name}")
        if _metadata_text(metadata, "symbol", path) != expected_symbol:
            raise StagingContractError(f"symbol_metadata_mismatch:{path.name}")
        missing = set(REQUIRED_COLUMNS) - set(parquet.schema_arrow.names)
        if missing:
            raise StagingContractError(
                "missing_parquet_columns:" + ",".join(sorted(missing)) + f":{path.name}"
            )
        row_count = parquet.metadata.num_rows
        if row_count <= 0:
            raise StagingContractError(f"empty_completed_fragment:{path.name}")
        raw_upper = _metadata_text(metadata, "request_before", path)
        upper = (
            _parse_bound(raw_upper, key="request_before", path=path)
            if raw_upper
            else None
        )
        raw_lower = metadata.get(b"next_before")
        lower = None
        if raw_lower is not None:
            try:
                text = raw_lower.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise StagingContractError(
                    f"invalid_parquet_metadata:next_before:{path.name}"
                ) from exc
            if text:
                lower = _parse_bound(text, key="next_before", path=path)
        return Fragment(
            path=path,
            relative_path=str(path),
            lower_bound_utc=lower,
            upper_bound_utc=upper,
            row_count=row_count,
        )
    finally:
        parquet.close()


def iter_fragments(
    root: Path,
    symbol: str,
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> Iterator[Fragment]:
    """Yield pages that can contain a bar END in ``[start_utc, end_utc)``.

    The window is applied to the page cursor span recorded in the Parquet
    metadata, so reading one KST day of one symbol does not open the ~4,000
    pages that hold other days.  A page whose cursors cannot be parsed is
    included (it is still fully validated when read).
    """

    root = Path(root)
    manifest = staging_manifest(root)
    batch_id = str(manifest["batch_id"])
    symbol_dir = root / "data" / f"symbol={symbol}"
    if not symbol_dir.is_dir():
        raise StagingContractError(f"unknown_symbol:{symbol}")
    window_start = _require_aware(start_utc, name="start_utc")
    window_end = _require_aware(end_utc, name="end_utc")
    window_start = window_start.astimezone(UTC) if window_start else None
    window_end = window_end.astimezone(UTC) if window_end else None
    for path in sorted(symbol_dir.glob("*.parquet")):
        fragment = fragment_header(
            path,
            expected_batch_id=batch_id,
            expected_symbol=symbol,
        )
        if window_end is not None and fragment.lower_bound_utc is not None:
            if fragment.lower_bound_utc >= window_end:
                continue
        if (
            window_start is not None
            and fragment.upper_bound_utc is not None
            and fragment.upper_bound_utc < window_start
        ):
            continue
        yield fragment


def _read_fragment(
    fragment: Fragment,
    *,
    symbol: str,
    batch_id: str,
) -> pa.Table:
    parquet = pq.ParquetFile(fragment.path)
    batches = []
    rows_read = 0
    try:
        for batch in parquet.iter_batches(
            batch_size=8192,
            columns=list(REQUIRED_COLUMNS),
        ):
            validate_batch(
                batch,
                symbol=symbol,
                batch_id=batch_id,
                path_name=fragment.path.name,
            )
            rows_read += batch.num_rows
            batches.append(batch)
    finally:
        parquet.close()
    if rows_read != fragment.row_count:
        raise StagingContractError(f"fragment_row_count_changed:{fragment.path.name}")
    return pa.Table.from_batches(batches)


def _with_bar_start(table: pa.Table) -> pa.Table:
    if BAR_START_COLUMN in table.column_names:
        return table
    timestamp_type = table.schema.field("time_utc").type
    unit = getattr(timestamp_type, "unit", None)
    if unit not in BAR_INTERVAL_TICKS:
        raise StagingContractError(f"unsupported_timestamp_unit:{unit}")
    bar_start = pc.cast(
        pc.subtract(
            pc.cast(table.column("time_utc"), pa.int64()),
            pa.scalar(BAR_INTERVAL_TICKS[unit], type=pa.int64()),
        ),
        timestamp_type,
    )
    index = table.schema.get_field_index("time_utc") + 1
    return table.add_column(index, BAR_START_COLUMN, bar_start)


def _apply_padding(table: pa.Table, padding: str) -> pa.Table:
    if padding not in PADDING_MODES:
        raise ValueError(f"padding must be one of {sorted(PADDING_MODES)}")
    column = table.column("is_padding")
    if padding == "keep":
        return table
    if padding == "only":
        return table.filter(column)
    return table.filter(pc.invert(column))


def _empty_table_schema() -> pa.Schema:
    """Physical schema of a staged page, for windows that match no page."""

    return pa.schema(
        [
            ("time_utc", pa.timestamp("us", tz="UTC")),
            ("session_date_kst", pa.date32()),
            ("symbol", pa.string()),
            ("session_segment", pa.string()),
            ("source", pa.string()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.float64()),
            ("value", pa.float64()),
            ("value_semantics", pa.string()),
            ("is_padding", pa.bool_()),
            ("pre_nxt", pa.string()),
            ("retrieved_at", pa.timestamp("us", tz="UTC")),
            ("batch_id", pa.string()),
        ]
    )


def read_symbol(
    root: Path,
    symbol: str,
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    session_date: date | None = None,
    padding: PaddingMode = "drop",
    columns: tuple[str, ...] | None = None,
    unique: bool = True,
) -> pa.Table:
    """Read and validate one symbol, sorted by bar START.

    ``start_utc``/``end_utc`` filter the provider label (bar END) as a half-open
    window; each bound is applied independently and must be timezone-aware.
    ``session_date`` filters ``session_date_kst`` exactly.  The result always
    carries ``time_utc`` (bar end) and ``bar_start_utc``, including for an empty
    window (the same projection and padding rules apply).
    """

    if padding not in PADDING_MODES:
        raise ValueError(f"padding must be one of {sorted(PADDING_MODES)}")
    if session_date is not None and (start_utc is not None or end_utc is not None):
        raise ValueError("session_date cannot be combined with start_utc/end_utc")
    start_utc = _require_aware(start_utc, name="start_utc")
    end_utc = _require_aware(end_utc, name="end_utc")
    root = Path(root)
    manifest = staging_manifest(root)
    batch_id = str(manifest["batch_id"])
    window_start = start_utc
    window_end = end_utc
    if session_date is not None:
        window_start = datetime.combine(session_date, time.min, tzinfo=KST)
        window_end = window_start + timedelta(days=1)
    tables = []
    for fragment in iter_fragments(
        root,
        symbol,
        start_utc=window_start,
        end_utc=window_end,
    ):
        table = _read_fragment(fragment, symbol=symbol, batch_id=batch_id)
        if session_date is not None:
            table = table.filter(
                pc.equal(
                    table.column("session_date_kst"),
                    pa.scalar(session_date, type=pa.date32()),
                )
            )
        else:
            if start_utc is not None:
                table = table.filter(
                    pc.greater_equal(table.column("time_utc"), pa.scalar(start_utc))
                )
            if end_utc is not None:
                table = table.filter(
                    pc.less(table.column("time_utc"), pa.scalar(end_utc))
                )
        tables.append(table)
    combined = (
        pa.concat_tables(tables)
        if tables
        else pa.Table.from_batches([], schema=_empty_table_schema())
    )
    if unique:
        distinct = pc.count_distinct(combined.column("time_utc")).as_py()
        if distinct != combined.num_rows:
            raise StagingContractError("duplicate_time_key")
    combined = _with_bar_start(combined).sort_by(BAR_START_COLUMN)
    combined = _apply_padding(combined, padding)
    if columns is not None:
        wanted = list(dict.fromkeys((*columns, BAR_START_COLUMN)))
        combined = combined.select(wanted)
    return combined


def read_symbol_day(
    root: Path,
    symbol: str,
    session_date: date,
    *,
    padding: PaddingMode = "drop",
    columns: tuple[str, ...] | None = None,
) -> pa.Table:
    """Read one KST session date for one symbol, sorted by bar START."""

    return read_symbol(
        root,
        symbol,
        session_date=session_date,
        padding=padding,
        columns=columns,
    )


__all__ = [
    "BAR_START_COLUMN",
    "PADDING_MODES",
    "Fragment",
    "fragment_header",
    "iter_fragments",
    "read_symbol",
    "read_symbol_day",
    "staging_manifest",
    "symbol_universe",
]

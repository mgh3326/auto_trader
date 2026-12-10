"""The frozen physical contract of the Toss Phase-2 staging corpus.

This module is the single definition of what a staged page may contain, shared by
the collector (``research.toss_phase2.collect``) and the offline reader
(``research.toss_phase2.read``).  (The staging-to-database loader was removed with the
dataset in hk 8657.)

It imports only :mod:`pyarrow` and the standard library: no database driver,
no HTTP client and no repository ``app`` module.
"""

from __future__ import annotations

import math
from datetime import timedelta, timezone

import pyarrow as pa
import pyarrow.compute as pc

STAGING_CONTRACT = "STAGING_ONLY_NOT_BACKTEST_INPUT"
SOURCE = "TOSS"
VALUE_SEMANTICS = "CLOSE_X_VOLUME_SYNTHETIC"
VALID_SESSION_SEGMENTS = frozenset({"NXT_PRE", "KRX_REGULAR", "NXT_POST"})

# This order is deliberately shared by Parquet reads, COPY records, the temp
# table, and the target INSERT.  It is the entire physical target schema: no
# public relation or KRX-only research table appears in this loader.
REQUIRED_COLUMNS = (
    "time_utc",
    "session_date_kst",
    "symbol",
    "session_segment",
    "source",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "value",
    "value_semantics",
    "is_padding",
    "pre_nxt",
    "retrieved_at",
    "batch_id",
)
NULLABLE_COLUMNS = frozenset({"pre_nxt"})

# The single physical type authority for a staged page.  Every reader result,
# the empty-window result and the per-page validation use this schema, so no
# caller guesses a column type.  Column order matches REQUIRED_COLUMNS.
STAGING_SCHEMA = pa.schema(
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
        ("pre_nxt", pa.bool_()),
        ("retrieved_at", pa.timestamp("us", tz="UTC")),
        ("batch_id", pa.string()),
    ]
)
if STAGING_SCHEMA.names != list(REQUIRED_COLUMNS):
    raise RuntimeError("STAGING_SCHEMA must match REQUIRED_COLUMNS order")

# A page whose ``pre_nxt`` is entirely null is written as Arrow ``null``.  That
# cast to ``bool`` is lossless, so it is the only physical type other than the
# declared one that a page may carry.
ACCEPTED_PHYSICAL_TYPES: dict[str, tuple[pa.DataType, ...]] = {
    "pre_nxt": (pa.null(),),
}

# Staging values are emitted as IEEE-754 doubles.  This admits only the
# round-off expected from serialising ``close * volume``, not a materially
# different synthetic value.
VALUE_RELATIVE_TOLERANCE = 1e-12
VALUE_ABSOLUTE_TOLERANCE = 1e-6

# One Toss 1-minute candle.  ``time_utc`` is the bar END (Toss timestamps are
# bar-end, hk 1086), so the bar START is ``time_utc - BAR_INTERVAL``.
KST = timezone(timedelta(hours=9))
BAR_INTERVAL = timedelta(minutes=1)
# ``time_utc`` is pinned to microseconds, so one minute is this many ticks.
MINUTE_TICKS_US = 60_000_000


class StagingContractError(RuntimeError):
    """A staged page violates the frozen staging contract."""


def _column(batch: pa.RecordBatch, name: str) -> pa.Array:
    index = batch.schema.get_field_index(name)
    if index < 0:
        raise StagingContractError(f"missing_batch_column:{name}")
    return batch.column(index)


def _check_physical_schema(batch: pa.RecordBatch, path_name: str) -> None:
    """Refuse any column whose Arrow type is not the declared physical type.

    This runs before any ``to_pylist()`` call: Python conversion drops
    sub-microsecond ticks and widens types, so a type check after conversion
    cannot see what the page actually stores.
    """

    for expected in STAGING_SCHEMA:
        index = batch.schema.get_field_index(expected.name)
        if index < 0:
            raise StagingContractError(f"missing_batch_column:{expected.name}")
        actual = batch.schema.field(index).type
        if actual == expected.type:
            continue
        if actual in ACCEPTED_PHYSICAL_TYPES.get(expected.name, ()):
            continue
        raise StagingContractError(
            f"unexpected_column_type:{expected.name}:{actual}:{path_name}"
        )


def validate_batch(
    batch: pa.RecordBatch,
    *,
    symbol: str,
    batch_id: str,
    path_name: str,
) -> None:
    """Reject any row that does not satisfy the staging contract."""

    _check_physical_schema(batch, path_name)
    for name in REQUIRED_COLUMNS:
        if name not in NULLABLE_COLUMNS and _column(batch, name).null_count:
            raise StagingContractError(f"null_required_value:{name}:{path_name}")

    segments = set(_column(batch, "session_segment").to_pylist())
    invalid_segments = segments - VALID_SESSION_SEGMENTS
    if invalid_segments:
        raise StagingContractError(
            "session_segment_unclassifiable:"
            + ",".join(sorted(str(value) for value in invalid_segments))
            + f":{path_name}"
        )
    if any(value != symbol for value in _column(batch, "symbol").to_pylist()):
        raise StagingContractError(f"fragment_symbol_row_mismatch:{path_name}")
    if any(value != SOURCE for value in _column(batch, "source").to_pylist()):
        raise StagingContractError(f"unexpected_row_source:{path_name}")
    if any(
        value != VALUE_SEMANTICS
        for value in _column(batch, "value_semantics").to_pylist()
    ):
        raise StagingContractError(f"unexpected_row_value_semantics:{path_name}")
    if any(value != batch_id for value in _column(batch, "batch_id").to_pylist()):
        raise StagingContractError(f"fragment_batch_id_row_mismatch:{path_name}")

    times = _column(batch, "time_utc").to_pylist()
    dates = _column(batch, "session_date_kst").to_pylist()
    for timestamp, session_date in zip(times, dates, strict=True):
        if timestamp.tzinfo is None or timestamp.astimezone(KST).date() != session_date:
            raise StagingContractError(f"session_date_timestamp_mismatch:{path_name}")
    # Minute alignment is checked on the stored integer ticks, not on Python
    # datetime fields, so it does not depend on the conversion above.
    ticks = pc.cast(_column(batch, "time_utc"), pa.int64()).to_pylist()
    if any(tick % MINUTE_TICKS_US for tick in ticks):
        raise StagingContractError(f"non_minute_timestamp:{path_name}")

    opens = _column(batch, "open").to_pylist()
    highs = _column(batch, "high").to_pylist()
    lows = _column(batch, "low").to_pylist()
    closes = _column(batch, "close").to_pylist()
    volumes = _column(batch, "volume").to_pylist()
    values = _column(batch, "value").to_pylist()
    for open_, high, low, close, volume, value in zip(
        opens,
        highs,
        lows,
        closes,
        volumes,
        values,
        strict=True,
    ):
        try:
            open_float = float(open_)
            high_float = float(high)
            low_float = float(low)
            close_float = float(close)
            volume_float = float(volume)
            value_float = float(value)
        except (TypeError, ValueError) as exc:
            raise StagingContractError(f"non_numeric_candle_value:{path_name}") from exc
        numeric_values = (
            open_float,
            high_float,
            low_float,
            close_float,
            volume_float,
            value_float,
        )
        if not all(math.isfinite(number) for number in numeric_values):
            raise StagingContractError(f"non_finite_candle_value:{path_name}")
        if volume_float < 0:
            raise StagingContractError(f"negative_volume:{path_name}")
        if min(open_float, high_float, low_float, close_float) < 0:
            raise StagingContractError(f"negative_ohlc_value:{path_name}")
        if high_float < max(open_float, close_float) or low_float > min(
            open_float, close_float
        ):
            raise StagingContractError(f"incoherent_ohlc_values:{path_name}")
        expected_value = close_float * volume_float
        if not math.isclose(
            value_float,
            expected_value,
            rel_tol=VALUE_RELATIVE_TOLERANCE,
            abs_tol=VALUE_ABSOLUTE_TOLERANCE,
        ):
            raise StagingContractError(f"synthetic_value_mismatch:{path_name}")

    paddings = _column(batch, "is_padding").to_pylist()
    if any(not isinstance(padding, bool) for padding in paddings):
        raise StagingContractError(f"invalid_padding_type:{path_name}")
    if any(
        padding is not (float(volume) == 0.0)
        for volume, padding in zip(volumes, paddings, strict=True)
    ):
        raise StagingContractError(f"invalid_padding_semantics:{path_name}")

"""Streaming reader: 1-minute corpus rows to regular-session aggregates.

This is the study's filtered path into `us-intraday-corpus-v1`. It goes
through the same gates as the corpus loader:

* `acknowledge_survivorship_bias=True` is required (the corpus is
  survivorship-biased; results must carry that label);
* every date is clipped to the exploration window; a range that reaches the
  sealed holdout raises `HoldoutAccessDenied` before any file is opened.

Rows are read per symbol chunk so the full 10 GiB partition is never held in
memory. Only regular-session bars (09:30 <= ET minute < 16:00) feed the
aggregates. Extended-hours bars are not read further.

pyarrow is imported lazily; the pure modules never need it.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from research.us_intraday_corpus import labels as corpus_labels
from research.us_intraday_corpus import loader as corpus_loader

from .constants import (
    ET,
    EXCHANGE_CALENDAR,
    EXPLORATION_END,
    EXPLORATION_START,
    FREQUENCY,
    REGULAR_CLOSE,
    REGULAR_OPEN,
)
from .sessions import SessionAgg

OPEN_MINUTE = REGULAR_OPEN.hour * 60 + REGULAR_OPEN.minute
CLOSE_MINUTE = REGULAR_CLOSE.hour * 60 + REGULAR_CLOSE.minute
DEFAULT_CHUNK_SIZE = 25
_COLUMNS = ["symbol", "ts_utc", "session_date", "open", "close"]


@dataclass
class ReadStats:
    chunks: int = 0
    rows_read: int = 0
    symbols_requested: int = 0
    symbols_with_rows: int = 0
    symbols_without_rows: list[str] = field(default_factory=list)


def _chunks(items: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def check_window(start: date, end: date) -> tuple[date, date]:
    """Clip [start, end] to the exploration window; refuse anything past it."""
    if start > end:
        raise ValueError("start must not be after end")
    if end > EXPLORATION_END:
        raise corpus_loader.HoldoutAccessDenied(
            f"end {end} reaches past the exploration window {EXPLORATION_END}; "
            "the holdout from 2025-01-01 is sealed"
        )
    clipped = max(start, EXPLORATION_START)
    if clipped > end:
        raise ValueError(
            f"window {start}..{end} lies entirely before the exploration window "
            f"{EXPLORATION_START}; nothing to read"
        )
    return clipped, end


def session_end_minutes(start: date, end: date) -> dict[date, int]:
    """ET minute-of-day where the regular session ends, per XNYS session in [start, end].

    From exchange_calendars: 16:00 on ordinary days, 13:00 on early-close days.
    Only sessions that end before CLOSE_MINUTE are returned; every other session
    ends at CLOSE_MINUTE.
    """
    import exchange_calendars as xc
    import pandas as pd

    calendar = xc.get_calendar(EXCHANGE_CALENDAR)
    ends: dict[date, int] = {}
    for session in calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end)):
        local = calendar.closes[session].tz_convert(ET)
        minute_of_day = local.hour * 60 + local.minute
        if minute_of_day != CLOSE_MINUTE:
            ends[session.date()] = minute_of_day
    return ends


def aggregate_table(
    table: object, session_ends: dict[date, int] | None = None
) -> dict[tuple[str, date], SessionAgg]:
    """Regular-session aggregates for one pyarrow table (pure over its contents).

    Expects columns: symbol (string), ts_utc (UTC timestamp), session_date
    (date), open, close (floats). `session_ends` maps early-close sessions to
    their ET end minute; every other session ends at CLOSE_MINUTE. Returns one
    `SessionAgg` per (symbol, day).
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    ts_ny = pc.cast(table["ts_utc"], pa.timestamp("us", tz="America/New_York"))
    minute = pc.add(pc.multiply(pc.hour(ts_ny), 60), pc.minute(ts_ny))
    ends = session_ends or {}
    keys = sorted(ends)
    # Position in the early-close list; any other session maps to the CLOSE_MINUTE sentinel.
    position = pc.fill_null(
        pc.index_in(table["session_date"], value_set=pa.array(keys, type=pa.date32())),
        len(keys),
    )
    end_minute = pc.take(
        pa.array([ends[k] for k in keys] + [CLOSE_MINUTE], type=pa.int64()), position
    )
    regular = (
        table.append_column("minute", minute)
        .append_column("end_minute", end_minute)
        .filter(
            pc.and_(pc.greater_equal(minute, OPEN_MINUTE), pc.less(minute, end_minute))
        )
    )
    if regular.num_rows == 0:
        return {}

    last = (
        regular.group_by(["symbol", "session_date"])
        .aggregate([("ts_utc", "max")])
        .rename_columns(["symbol", "session_date", "ts_utc"])
    )
    exits = regular.join(
        last, keys=["symbol", "session_date", "ts_utc"], join_type="inner"
    )
    exits = exits.select(["symbol", "session_date", "ts_utc", "close"])

    opens = regular.filter(pc.equal(regular["minute"], OPEN_MINUTE)).select(
        ["symbol", "session_date", "ts_utc", "open"]
    )

    aggs: dict[tuple[str, date], SessionAgg] = {}
    open_by_key: dict[tuple[str, date], tuple[float, datetime]] = {}
    for row in opens.to_pylist():
        key = (row["symbol"], row["session_date"])
        open_by_key.setdefault(key, (float(row["open"]), _utc(row["ts_utc"])))
    for row in exits.to_pylist():
        key = (row["symbol"], row["session_date"])
        open_price, open_ts = open_by_key.get(key, (None, None))
        aggs[key] = SessionAgg(
            symbol=row["symbol"],
            day=row["session_date"],
            open_price=open_price,
            open_ts=open_ts,
            exit_price=float(row["close"]),
            last_ts=_utc(row["ts_utc"]),
        )
    for key, (open_price, open_ts) in open_by_key.items():
        if key not in aggs:
            aggs[key] = SessionAgg(
                symbol=key[0],
                day=key[1],
                open_price=open_price,
                open_ts=open_ts,
                exit_price=None,
                last_ts=None,
            )
    return aggs


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"expected an aware timestamp, got {value!r}")
    return value.astimezone(UTC)


def read_session_aggregates(
    corpus_root: Path,
    symbols: Iterable[str],
    *,
    start: date,
    end: date,
    acknowledge_survivorship_bias: bool = False,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> tuple[dict[tuple[str, date], SessionAgg], ReadStats]:
    """Read regular-session aggregates for `symbols` over [start, end]."""
    if not acknowledge_survivorship_bias:
        raise corpus_loader.SurvivorshipBiasNotAcknowledged(
            "Refusing to read the corpus without the survivorship label. "
            + corpus_labels.SURVIVORSHIP_NOTE
        )
    start, end = check_window(start, end)
    import pyarrow.dataset as ds

    dataset_dir = Path(corpus_root) / "dataset" / f"freq={FREQUENCY}"
    if not dataset_dir.exists():
        raise FileNotFoundError(f"no exploration data at {dataset_dir}")
    dataset = ds.dataset(str(dataset_dir), format="parquet", partitioning="hive")

    session_ends = session_end_minutes(start, end)
    wanted = sorted({s.upper() for s in symbols})
    stats = ReadStats(symbols_requested=len(wanted))
    aggs: dict[tuple[str, date], SessionAgg] = {}
    present: set[str] = set()
    for chunk in _chunks(wanted, chunk_size):
        stats.chunks += 1
        table = dataset.to_table(
            columns=_COLUMNS,
            filter=(
                ds.field("symbol").isin(chunk)
                & (ds.field("session_date") >= start)
                & (ds.field("session_date") <= end)
            ),
        )
        stats.rows_read += table.num_rows
        for key, agg in aggregate_table(table, session_ends).items():
            aggs[key] = agg
            present.add(key[0])
    stats.symbols_with_rows = len(present)
    stats.symbols_without_rows = sorted(set(wanted) - present)
    return aggs, stats

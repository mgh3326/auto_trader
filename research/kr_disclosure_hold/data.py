"""Read-only loading of the study inputs (the only module that touches the database).

Every statement runs inside one ``REPEATABLE READ, READ ONLY`` transaction with a
statement timeout, and ``assert_select`` refuses anything that is not a single
SELECT/WITH before it is sent. Each result set feeds a running sha256 so the run
can record exactly which rows it read.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from research.kr_disclosure_hold.arms import StudyInputs
from research.kr_disclosure_hold.events import Receipt, receipt_from_row
from research.kr_disclosure_hold.market import MinuteBar
from research.kr_disclosure_hold.spec import KST, MARKET

READ_ONLY_BEGIN = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
STATEMENT_TIMEOUT = "SET LOCAL statement_timeout = '120s'"
LOOKBACK_CALENDAR_DAYS = 40  # covers HOLD_SESSIONS plus holidays
_WRITE_WORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|UPSERT|TRUNCATE|ALTER|DROP|CREATE|GRANT|REVOKE|"
    r"COPY|CALL|DO|LOCK|VACUUM|REINDEX|CLUSTER|COMMENT|SECURITY|REFRESH|NOTIFY|"
    r"PREPARE|EXECUTE|INTO|SET_CONFIG|NEXTVAL|SETVAL|PG_\w+|DBLINK\w*|FOR\s+UPDATE|FOR\s+SHARE)\b",
    re.IGNORECASE,
)


class ReadOnlyViolation(RuntimeError):
    """A statement that is not a single read was about to be sent."""


def assert_select(sql: str) -> None:
    body = sql.strip().rstrip(";").strip()
    if ";" in body:
        raise ReadOnlyViolation("multiple statements are not allowed")
    if not re.match(r"^(SELECT|WITH)\b", body, re.IGNORECASE):
        raise ReadOnlyViolation("only SELECT or WITH statements are allowed")
    if _WRITE_WORDS.search(body):
        raise ReadOnlyViolation(
            "statement contains a write or session-changing keyword"
        )


SQL_BARS = """
SELECT symbol, time_utc, open, high, low, close, volume, value
FROM research.kr_candles_1m
WHERE venue = 'KRX'
  AND session_segment = 'KRX_REGULAR'
  AND time_utc >= :lo AND time_utc < :hi
  AND (
    (time_utc AT TIME ZONE 'Asia/Seoul')::time BETWEEN time '09:00' AND time '09:15'
    OR (time_utc AT TIME ZONE 'Asia/Seoul')::time = time '15:19'
  )
ORDER BY symbol, time_utc
"""

SQL_RECEIPTS = """
SELECT symbol, event_date, published_at, published_precision, first_received_at,
       title, raw_payload_json ->> 'report_nm' AS report_nm,
       raw_payload_json ->> 'rcept_dt' AS rcept_dt_text
FROM market_events
WHERE source = 'dart' AND category = 'disclosure' AND market = 'kr'
  AND symbol IS NOT NULL
  AND event_date >= :lo_date AND event_date <= :hi_date
  AND (
    title LIKE '%유상증자결정%' OR title LIKE '%전환사채권발행결정%'
    OR title LIKE '%신주인수권부사채권발행결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%유상증자결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%전환사채권발행결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%신주인수권부사채권발행결정%'
  )
ORDER BY symbol, event_date
"""

SQL_PARTITIONS = """
SELECT partition_date, status
FROM market_event_ingestion_partitions
WHERE source = 'dart' AND category = 'disclosure' AND market = 'kr'
  AND partition_date >= :lo_date AND partition_date <= :hi_date
"""


def _canon(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if value is not None else ""


class _Digest:
    def __init__(self) -> None:
        self._h = hashlib.sha256()
        self.rows = 0

    def add(self, row: tuple[Any, ...]) -> None:
        self.rows += 1
        self._h.update("|".join(_canon(v) for v in row).encode("utf-8"))
        self._h.update(b"\n")

    def hexdigest(self) -> str:
        return self._h.hexdigest()


@dataclass(frozen=True)
class LoadedInputs:
    study: StudyInputs
    row_counts: dict[str, int]
    input_sha256: dict[str, str]


def trading_sessions(start: date, end: date, is_session) -> list[date]:
    days: list[date] = []
    current = start
    while current <= end:
        if is_session(MARKET, current):
            days.append(current)
        current += timedelta(days=1)
    return days


def _kst_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=KST)


def _as_bar(row: tuple[Any, ...]) -> tuple[str, MinuteBar]:
    symbol, start_utc, open_, high, low, close, volume, value = row
    return symbol, MinuteBar(
        symbol=symbol,
        start_utc=start_utc,
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=None if volume is None else Decimal(volume),
        value=None if value is None else Decimal(value),
    )


def assemble(
    *,
    window: tuple[date, date],
    bars_rows: list[tuple[Any, ...]],
    receipt_rows: list[dict[str, Any]],
    partition_rows: list[tuple[date, str]],
    is_session,
) -> LoadedInputs:
    """Build ``StudyInputs`` from fetched rows. Pure: rows come from ``load_inputs``."""
    start, end = window
    lookback_start = start - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    sessions_all = trading_sessions(
        lookback_start, end + timedelta(days=10), is_session
    )
    window_sessions = tuple(d for d in sessions_all if start <= d <= end)
    after_end = [d for d in sessions_all if d > end]
    if not after_end:
        raise ValueError("calendar has no session after the window end")
    bars: dict[date, dict[str, list[MinuteBar]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in bars_rows:
        symbol, bar = _as_bar(row)
        bars[bar.start_kst.date()][symbol].append(bar)
    receipts: dict[str, list[Receipt]] = defaultdict(list)
    for row in receipt_rows:
        receipt = receipt_from_row(row)
        if receipt is not None:
            receipts[row["symbol"]].append(receipt)
    collected = frozenset(d for d, status in partition_rows if status == "succeeded")
    study = StudyInputs(
        window_sessions=window_sessions,
        sessions_all=tuple(sessions_all),
        bars={day: dict(by_symbol) for day, by_symbol in bars.items()},
        receipts={symbol: list(items) for symbol, items in receipts.items()},
        collected_days=collected,
    )
    return LoadedInputs(study=study, row_counts={}, input_sha256={})


async def load_inputs(window: tuple[date, date], is_session) -> LoadedInputs:
    """Read the four inputs from the production database in one read-only transaction."""
    from sqlalchemy import text

    from app.core.db import AsyncSessionLocal

    start, end = window
    lookback_start = start - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    lo_utc = _kst_midnight(lookback_start)
    hi_utc = _kst_midnight(end + timedelta(days=10))
    digests = {name: _Digest() for name in ("bars", "receipts", "partitions")}
    async with AsyncSessionLocal() as session:
        await session.execute(text(READ_ONLY_BEGIN))
        await session.execute(text(STATEMENT_TIMEOUT))

        async def fetch(
            name: str, sql: str, params: dict[str, Any]
        ) -> list[tuple[Any, ...]]:
            assert_select(sql)
            result = await session.execute(text(sql), params)
            rows = [tuple(r) for r in result.fetchall()]
            for row in rows:
                digests[name].add(row)
            return rows

        bars_rows = await fetch("bars", SQL_BARS, {"lo": lo_utc, "hi": hi_utc})
        receipt_raw = await fetch(
            "receipts",
            SQL_RECEIPTS,
            {"lo_date": lookback_start, "hi_date": end},
        )
        partition_rows = await fetch(
            "partitions",
            SQL_PARTITIONS,
            {"lo_date": lookback_start, "hi_date": end + timedelta(days=10)},
        )
        await session.rollback()

    names = (
        "symbol",
        "event_date",
        "published_at",
        "published_precision",
        "first_received_at",
        "title",
        "report_nm",
        "rcept_dt_text",
    )
    receipt_rows = [dict(zip(names, row, strict=True)) for row in receipt_raw]
    loaded = assemble(
        window=window,
        bars_rows=bars_rows,
        receipt_rows=receipt_rows,
        partition_rows=[(d, s) for d, s in partition_rows],
        is_session=is_session,
    )
    return LoadedInputs(
        study=loaded.study,
        row_counts={
            "bars": len(bars_rows),
            "receipts": len(receipt_rows),
            "partitions": len(partition_rows),
        },
        input_sha256={name: d.hexdigest() for name, d in digests.items()},
    )


def canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )

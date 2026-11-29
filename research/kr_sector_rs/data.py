"""Read-only pi database boundary for the KR sector-strength study."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from research.kr_sector_rs.engine import (
    DailyBar,
    MinuteBar,
    SectorAssignment,
    StudyInputs,
)
from research.kr_sector_rs.spec import DESIGN_END, DESIGN_START

KST = ZoneInfo("Asia/Seoul")
READ_ONLY_BEGIN = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
STATEMENT_TIMEOUT = "SET LOCAL statement_timeout = '120s'"
WRITE_WORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|UPSERT|TRUNCATE|ALTER|DROP|CREATE|GRANT|REVOKE|"
    r"COPY|CALL|DO|LOCK|VACUUM|REINDEX|CLUSTER|COMMENT|SECURITY|REFRESH|NOTIFY|"
    r"PREPARE|EXECUTE|INTO|SET_CONFIG|NEXTVAL|SETVAL|PG_\w*|DBLINK\w*|"
    r"FOR\s+UPDATE|FOR\s+SHARE)\b",
    re.IGNORECASE,
)

SQL_DAILY = """
SELECT (time AT TIME ZONE 'Asia/Seoul')::date AS session_date,
       symbol, close, first_received_at
FROM public.kr_candles_1d
WHERE venue = 'KRX' AND time::date >= :lo AND time::date < :hi
ORDER BY symbol, time, first_received_at
"""

SQL_ASSIGNMENTS = """
SELECT u.symbol, u.sector_id, u.sector_updated_at
FROM public.kr_symbol_universe AS u
JOIN public.symbol_sectors AS s ON s.id = u.sector_id
WHERE u.sector_id IS NOT NULL AND s.market = 'kr'
ORDER BY u.symbol
"""

SQL_MINUTE = """
SELECT session_date_kst, symbol,
       (time_utc AT TIME ZONE 'Asia/Seoul')::time AS start_kst,
       open, high, low, close, volume, value, retrieved_at
FROM research.kr_candles_1m
WHERE venue = 'KRX' AND session_segment = 'KRX_REGULAR'
  AND session_date_kst >= :lo AND session_date_kst < :hi
  AND ((time_utc AT TIME ZONE 'Asia/Seoul')::time BETWEEN time '09:00' AND time '09:15'
       OR (time_utc AT TIME ZONE 'Asia/Seoul')::time = time '15:19')
ORDER BY session_date_kst, symbol, time_utc
"""


class ReadOnlyViolation(RuntimeError):
    """Raised before a non-read query can reach the database."""


def assert_select(sql: str) -> None:
    body = sql.strip().rstrip(";").strip()
    if ";" in body or not re.match(r"^SELECT\b", body, re.IGNORECASE):
        raise ReadOnlyViolation("only one SELECT statement is allowed")
    if WRITE_WORDS.search(body):
        raise ReadOnlyViolation("query contains a write or session-changing keyword")


class _Digest:
    def __init__(self) -> None:
        self._hash = hashlib.sha256()
        self.rows = 0

    def add(self, row: tuple[Any, ...]) -> None:
        self.rows += 1
        fields = []
        for value in row:
            if isinstance(value, Decimal):
                fields.append(format(value, "f"))
            elif isinstance(value, (date, datetime, time)):
                fields.append(value.isoformat())
            else:
                fields.append("" if value is None else str(value))
        self._hash.update(("|".join(fields) + "\n").encode("utf-8"))

    def hexdigest(self) -> str:
        return self._hash.hexdigest()


@dataclass(frozen=True)
class LoadedInputs:
    study: StudyInputs
    row_counts: dict[str, int]
    input_sha256: dict[str, str]


def _session_dates(start: date, end: date, is_session) -> tuple[date, ...]:
    dates: list[date] = []
    current = start
    while current <= end:
        if is_session("kr", current):
            dates.append(current)
        current += timedelta(days=1)
    return tuple(dates)


def _read_scope(
    start: date, end: date, is_session
) -> tuple[date, date, tuple[date, ...]]:
    """Bound every input and outcome read to the registered window and lookback."""
    _in_window_only(start, end)
    return (
        start - timedelta(days=260),
        end + timedelta(days=1),
        _session_dates(start, end, is_session),
    )


def _as_minute_bar(row: tuple[Any, ...]) -> MinuteBar:
    day, symbol, start_time, open_, high, low, close, volume, value, retrieved_at = row
    return MinuteBar(
        day=day,
        symbol=symbol,
        start=start_time,
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal(volume),
        value=None if value is None else Decimal(value),
        retrieved_at=retrieved_at,
    )


def _in_window_only(start: date, end: date) -> None:
    if (start, end) != (DESIGN_START, DESIGN_END):
        raise ValueError("this version only permits the registered 2024 design window")
    if end >= date(2025, 1, 1):
        raise ValueError("sealed 2025+ history is not available to this command")


async def load_inputs(start: date, end: date, is_session) -> LoadedInputs:
    """Read fixed 2024 design inputs in one repeatable-read, read-only transaction."""
    daily_lo, window_hi_exclusive, sessions = _read_scope(start, end, is_session)
    from sqlalchemy import text

    from app.core.db import AsyncSessionLocal

    digests = {name: _Digest() for name in ("daily", "assignments", "minute")}
    async with AsyncSessionLocal() as session:
        await session.execute(text(READ_ONLY_BEGIN))
        await session.execute(text(STATEMENT_TIMEOUT))

        async def fetch(
            name: str, sql: str, params: dict[str, Any]
        ) -> list[tuple[Any, ...]]:
            assert_select(sql)
            result = await session.execute(text(sql), params)
            rows = [tuple(row) for row in result.fetchall()]
            for row in rows:
                digests[name].add(row)
            return rows

        daily_rows = await fetch(
            "daily", SQL_DAILY, {"lo": daily_lo, "hi": window_hi_exclusive}
        )
        assignments_rows = await fetch("assignments", SQL_ASSIGNMENTS, {})
        minute_rows = await fetch(
            "minute", SQL_MINUTE, {"lo": start, "hi": window_hi_exclusive}
        )
        await session.rollback()

    sessions_with_next = sessions
    daily_bars = tuple(
        DailyBar(
            day=day,
            symbol=symbol,
            close=Decimal(close),
            first_received_at=first_received_at,
        )
        for day, symbol, close, first_received_at in daily_rows
    )
    assignments = tuple(
        SectorAssignment(symbol=symbol, sector_id=sector_id, available_at=available_at)
        for symbol, sector_id, available_at in assignments_rows
    )
    minute_bars = tuple(_as_minute_bar(row) for row in minute_rows)
    return LoadedInputs(
        study=StudyInputs(
            sessions=sessions,
            sessions_with_next=sessions_with_next,
            daily_bars=daily_bars,
            assignments=assignments,
            minute_bars=minute_bars,
        ),
        row_counts={name: item.rows for name, item in digests.items()},
        input_sha256={name: item.hexdigest() for name, item in digests.items()},
    )

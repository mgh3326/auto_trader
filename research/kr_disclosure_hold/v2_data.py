"""Read-only loading of the v2 study inputs (the only v2 module that touches the database).

One ``REPEATABLE READ, READ ONLY`` transaction with a statement timeout; every statement
passes ``assert_select`` (the v1 guard) before it is sent. The receipt and partition
statements are the v1 ones, unchanged. Only the daily-bar statement is new.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.data import (
    READ_ONLY_BEGIN,
    SQL_PARTITIONS,
    SQL_RECEIPTS,
    STATEMENT_TIMEOUT,
    _Digest,
    assert_select,
    trading_sessions,
)
from research.kr_disclosure_hold.events import Receipt, receipt_from_row
from research.kr_disclosure_hold.v2_engine import DailyBar, V2Inputs

__all__ = ["V2Loaded", "assemble_v2", "load_inputs_v2"]

# Calendar lookback: HOLD_SESSIONS plus BREAKOUT_LOOKBACK_SESSIONS plus the decision
# session's neighbours and holidays. 60 calendar days covers 26 sessions with margin.
LOOKBACK_CALENDAR_DAYS = 60
# Calendar days read after the window end; must give at least max(HORIZONS) sessions.
LOOKAHEAD_CALENDAR_DAYS = 20

SQL_DAILY_BARS = """
SELECT b.symbol,
       (b.time AT TIME ZONE 'Asia/Seoul')::date AS session_date,
       b.open, b.high, b.low, b.close, b.volume, b.value
FROM public.kr_candles_1d AS b
WHERE b.venue = 'KRX'
  AND b.time >= :lo AND b.time < :hi
ORDER BY b.symbol, b.time
"""


def read_plan(window: tuple[date, date], as_of: date | None = None) -> date:
    """Last calendar day the study may read.

    A window that ends before the sealed test period reads no row on or after
    ``LABEL_LIMIT``. A window that reaches the test period reads through ``as_of`` minus
    one day, so a day is read only after it has settled; without ``as_of`` it reads the
    full lookahead (the CLI refuses a test look without ``as_of``). Decisions whose exits
    fall after the last loaded session are purged by the engine, never dropped silently.
    """
    _start, end = window
    limit = date.fromisoformat(spec.LABEL_LIMIT)
    last = end + timedelta(days=LOOKAHEAD_CALENDAR_DAYS)
    if end < limit:
        return min(last, limit - timedelta(days=1))
    if as_of is not None:
        return min(last, as_of - timedelta(days=1))
    return last


@dataclass(frozen=True)
class V2Loaded:
    study: V2Inputs
    row_counts: dict[str, int]
    input_sha256: dict[str, str]


def _bar(row: tuple[Any, ...]) -> DailyBar:
    symbol, session, open_, high, low, close, volume, value = row
    return DailyBar(
        symbol=symbol,
        session=session,
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal(volume),
        value=Decimal(value),
    )


def assemble_v2(
    *,
    window: tuple[date, date],
    bar_rows: list[tuple[Any, ...]],
    receipt_rows: list[dict[str, Any]],
    partition_rows: list[tuple[date, str]],
    is_session: Callable[[str, date], bool],
    as_of: date | None = None,
) -> V2Loaded:
    """Build ``V2Inputs`` from fetched rows. Pure: rows come from ``load_inputs_v2``."""
    start, end = window
    lookback_start = start - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    last = read_plan(window, as_of)
    sessions_all = trading_sessions(lookback_start, last, is_session)
    window_sessions = tuple(d for d in sessions_all if start <= d <= end)
    bars: dict[date, dict[str, DailyBar]] = {}
    for row in bar_rows:
        bar = _bar(row)
        bars.setdefault(bar.session, {})[bar.symbol] = bar
    receipts: dict[str, list[Receipt]] = {}
    for row in receipt_rows:
        receipt = receipt_from_row(row)
        if receipt is not None:
            receipts.setdefault(row["symbol"], []).append(receipt)
    collected = frozenset(d for d, status in partition_rows if status == "succeeded")
    study = V2Inputs(
        window_sessions=window_sessions,
        sessions_all=tuple(sessions_all),
        bars=bars,
        receipts={symbol: list(items) for symbol, items in receipts.items()},
        collected_days=collected,
    )
    return V2Loaded(study=study, row_counts={}, input_sha256={})


async def load_inputs_v2(
    window: tuple[date, date], is_session, as_of: date | None = None
) -> V2Loaded:
    """Read the three inputs from the production database in one read-only transaction."""
    from sqlalchemy import text

    from app.core.db import AsyncSessionLocal

    start, end = window
    lookback_start = start - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    last = read_plan(window, as_of)
    after_last = last + timedelta(days=1)
    kst = ZoneInfo("Asia/Seoul")
    lo_utc = datetime(
        lookback_start.year, lookback_start.month, lookback_start.day, tzinfo=kst
    )
    hi_utc = datetime(after_last.year, after_last.month, after_last.day, tzinfo=kst)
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

        bar_rows = await fetch("bars", SQL_DAILY_BARS, {"lo": lo_utc, "hi": hi_utc})
        receipt_raw = await fetch(
            "receipts", SQL_RECEIPTS, {"lo_date": lookback_start, "hi_date": end}
        )
        partition_rows = await fetch(
            "partitions",
            SQL_PARTITIONS,
            {"lo_date": lookback_start, "hi_date": last},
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
    loaded = assemble_v2(
        window=window,
        bar_rows=bar_rows,
        receipt_rows=receipt_rows,
        partition_rows=[(d, s) for d, s in partition_rows],
        is_session=is_session,
        as_of=as_of,
    )
    return V2Loaded(
        study=loaded.study,
        row_counts={
            "daily_bars": len(bar_rows),
            "receipts": len(receipt_rows),
            "partitions": len(partition_rows),
        },
        input_sha256={name: d.hexdigest() for name, d in digests.items()},
    )

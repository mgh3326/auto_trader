"""Read-only loading of the v2 study inputs (the only v2 module that touches the database).

One ``REPEATABLE READ, READ ONLY`` transaction with a statement timeout; every statement
passes ``assert_select`` (the v1 guard) before it is sent. The v2 receipt query includes
NULL-symbol Korean disclosures so the shared DART resolver can map them at read time.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from app.services.market_events.dart_symbol_resolution import (
    RESOLUTION_REASONS,
    resolve_dart_symbol_by_name,
)
from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.data import (
    READ_ONLY_BEGIN,
    SQL_PARTITIONS,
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
ELIGIBLE_CORP_CLASSES = ("Y", "K", "유", "코")

SQL_RECEIPTS_V2 = """
SELECT raw_payload_json ->> 'rcept_no' AS rcept_no,
       source_event_id, symbol, event_date, published_at, published_precision,
       first_received_at, title,
       raw_payload_json ->> 'report_nm' AS report_nm,
       raw_payload_json ->> 'rcept_dt' AS rcept_dt_text,
       raw_payload_json ->> 'corp_name' AS corp_name,
       raw_payload_json ->> 'corp_code' AS corp_code,
       raw_payload_json ->> 'corp_cls' AS corp_cls
FROM market_events
WHERE source = 'dart' AND category = 'disclosure' AND market = 'kr'
  AND raw_payload_json ->> 'corp_cls' IN ('Y', 'K', '유', '코')
  AND event_date >= :lo_date AND event_date <= :hi_date
  AND (
    title LIKE '%유상증자결정%' OR title LIKE '%전환사채권발행결정%'
    OR title LIKE '%신주인수권부사채권발행결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%유상증자결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%전환사채권발행결정%'
    OR raw_payload_json ->> 'report_nm' LIKE '%신주인수권부사채권발행결정%'
  )
ORDER BY event_date, source_event_id
"""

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
    receipt_symbol_resolution: list[dict[str, Any]]
    symbol_resolution_counts: dict[str, Any]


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
    corp_registry: dict[str, list[dict[str, str]]] | None = None,
    judged: bool = False,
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
    resolution_rows: list[dict[str, Any]] = []
    unresolved_dates: set[date] = set()
    resolved_counts = {"stored": 0, "inferred_name_registry": 0}
    unresolved_counts = dict.fromkeys(RESOLUTION_REASONS, 0)
    for row in receipt_rows:
        receipt = receipt_from_row(row)
        if receipt is None:
            continue
        if row.get("corp_cls") not in ELIGIBLE_CORP_CLASSES:
            continue
        symbol = row.get("symbol")
        basis: str | None = None
        reason: str | None = None
        if symbol:
            basis = "stored"
        elif judged and not str(row.get("corp_code") or "").strip():
            # A current name match is not historical issuer evidence. On a
            # judged run, only a filing corp_code can support an inferred hold.
            reason = "no_registry_match"
        else:
            symbol, reason = resolve_dart_symbol_by_name(
                row.get("corp_name"), corp_registry, corp_code=row.get("corp_code")
            )
            if symbol:
                basis = "inferred_name_registry"

        if basis:
            resolved_counts[basis] += 1
        elif reason in unresolved_counts:
            unresolved_counts[reason] += 1
            unresolved_dates.add(row["event_date"])

        resolution_rows.append(
            {
                "rcept_no": row.get("rcept_no") or row.get("source_event_id"),
                "event_date": row["event_date"].isoformat(),
                "symbol": symbol,
                "basis": basis,
                "reason": reason,
            }
        )
        if not symbol:
            continue
        receipt = receipt_from_row({**row, "symbol_basis": basis})
        if receipt is not None:
            receipts.setdefault(symbol, []).append(receipt)
    collected = frozenset(
        d
        for d, status in partition_rows
        if status == "succeeded" and d not in unresolved_dates
    )
    study = V2Inputs(
        window_sessions=window_sessions,
        sessions_all=tuple(sessions_all),
        bars=bars,
        receipts={symbol: list(items) for symbol, items in receipts.items()},
        collected_days=collected,
    )
    return V2Loaded(
        study=study,
        row_counts={},
        input_sha256={},
        receipt_symbol_resolution=resolution_rows,
        symbol_resolution_counts={
            "eligible_receipts": len(resolution_rows),
            "resolved": resolved_counts,
            "unresolved": unresolved_counts,
        },
    )


async def load_inputs_v2(
    window: tuple[date, date],
    is_session,
    *,
    corp_registry: dict[str, list[dict[str, str]]] | None,
    judged: bool = False,
    as_of: date | None = None,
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
    registry_payload = json.dumps(
        corp_registry, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    registry_sha256 = hashlib.sha256(registry_payload.encode()).hexdigest()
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
            "receipts",
            SQL_RECEIPTS_V2,
            {"lo_date": lookback_start, "hi_date": end},
        )
        partition_rows = await fetch(
            "partitions",
            SQL_PARTITIONS,
            {"lo_date": lookback_start, "hi_date": last},
        )
        await session.rollback()

    names = (
        "rcept_no",
        "source_event_id",
        "symbol",
        "event_date",
        "published_at",
        "published_precision",
        "first_received_at",
        "title",
        "report_nm",
        "rcept_dt_text",
        "corp_name",
        "corp_code",
        "corp_cls",
    )
    receipt_rows = [dict(zip(names, row, strict=True)) for row in receipt_raw]
    loaded = assemble_v2(
        window=window,
        bar_rows=bar_rows,
        receipt_rows=receipt_rows,
        partition_rows=[(d, s) for d, s in partition_rows],
        is_session=is_session,
        corp_registry=corp_registry,
        judged=judged,
        as_of=as_of,
    )
    for resolved in loaded.receipt_symbol_resolution:
        digests["receipts"].add(
            (
                resolved["rcept_no"],
                resolved["event_date"],
                resolved["symbol"],
                resolved["basis"],
                resolved["reason"],
            )
        )
    return V2Loaded(
        study=loaded.study,
        row_counts={
            "daily_bars": len(bar_rows),
            "receipts": len(receipt_rows),
            "partitions": len(partition_rows),
        },
        input_sha256={
            **{name: d.hexdigest() for name, d in digests.items()},
            "corp_registry": registry_sha256,
        },
        receipt_symbol_resolution=loaded.receipt_symbol_resolution,
        symbol_resolution_counts=loaded.symbol_resolution_counts,
    )

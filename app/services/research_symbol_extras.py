"""Storage-first KR symbol context, refreshed on demand through existing collectors."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from app.core.db import AsyncSessionLocal
from app.core.timezone import KST
from app.schemas.research_latest_context import ContextStatus, LatestContextPart
from app.services.fnguide_consensus.client import FnguideClient
from app.services.fnguide_consensus.collector import collect_pages
from app.services.fnguide_consensus.parser import PAGES, ParsedPage
from app.services.fnguide_consensus.query import read_latest_fundamentals
from app.services.fnguide_consensus.writer import FnguideSnapshotWriter
from app.services.kr_short_credit.collector import collect
from app.services.kr_short_credit.fetch import RequestPacer
from app.services.kr_short_credit.reader import read_latest_short_credit
from app.services.kr_short_credit.rows import SymbolRows
from app.services.kr_short_credit.store import insert_symbol_rows
from app.services.kr_short_credit.view import build_read_view
from app.services.market_events.session_calendar import (
    previous_trading_session,
    trading_session_status,
)
from app.services.research_candles.session_segment import KRX_REGULAR, krx_equity_window

PART_TIMEOUT_SECONDS = 8


async def _read_fundamentals(symbol: str, day: date) -> list[dict[str, Any]]:
    async with AsyncSessionLocal() as db:
        return await read_latest_fundamentals(db, symbol, day)


async def _refresh_fundamentals(
    symbol: str, pages: tuple[str, ...], day: date, on_send: Callable[[], None]
) -> str | None:
    async def write(page: ParsedPage) -> None:
        async with AsyncSessionLocal.begin() as db:
            await FnguideSnapshotWriter(db).write_page(page)

    async with FnguideClient(on_send=on_send) as client:
        result = await collect_pages(client, [symbol], pages, day, on_parsed=write)
    return result.failures[0].error_class if result.failures else None


async def _read_short_credit(symbol: str) -> list[dict[str, Any]]:
    async with AsyncSessionLocal() as db:
        series = await read_latest_short_credit(db, symbol)
    return [
        {
            **asdict(row),
            "trade_date": row.trade_date.isoformat(),
            "provider_updated_at": row.provider_updated_at.isoformat(),
        }
        for row in series.values()
        if row is not None
    ]


async def _refresh_short_credit(symbol: str, on_send: Callable[[], None]) -> str | None:
    async def write(rows: SymbolRows) -> dict[str, int]:
        async with AsyncSessionLocal.begin() as db:
            return await insert_symbol_rows(db, rows)

    view = build_read_view(on_send=on_send)
    try:
        result = await collect(
            view=view, symbols=[symbol], pacer=RequestPacer(), write=write
        )
    finally:
        await view.aclose()
    return result["failures"][0]["error_class"] if result["failures"] else None


def _last_settled_session(now: datetime, day: date) -> date | None:
    status = trading_session_status("kr", day)
    if status == "unknown":
        return None
    if status == "open":
        window = krx_equity_window(day, KRX_REGULAR)
        if window is None:
            return None
        if now >= window[1]:
            return day
    return previous_trading_session("kr", day)


def _missing_pages(items: list[dict[str, Any]], day: date) -> tuple[str, ...]:
    fresh = {item["page"] for item in items if item["observed_date"] == day.isoformat()}
    return tuple(page for page in PAGES if page not in fresh)


def _short_credit_fresh(items: list[dict[str, Any]], settled: date) -> bool:
    return any(item["trade_date"] >= settled.isoformat() for item in items)


async def _symbol_part(
    symbol: str, market: str, now: datetime, *, fundamentals: bool
) -> tuple[LatestContextPart, int]:
    source = "fnguide" if fundamentals else "toss"
    if market != "kr" or re.fullmatch(r"[0-9]{6}", symbol) is None:
        return LatestContextPart(status="unsupported", source=source), 0

    calls = 0

    def on_send() -> None:
        nonlocal calls
        calls += 1

    day = now.astimezone(KST).date()
    items: list[dict[str, Any]] = []
    error_class = None
    try:
        async with asyncio.timeout(PART_TIMEOUT_SECONDS):
            if fundamentals:
                items = await _read_fundamentals(symbol, day)
                if pages := _missing_pages(items, day):
                    error_class = await _refresh_fundamentals(
                        symbol, pages, day, on_send
                    )
                    items = await _read_fundamentals(symbol, day)
            else:
                items = await _read_short_credit(symbol)
                settled = _last_settled_session(now, day)
                if settled is None:
                    error_class = "CalendarUnavailable"
                elif not _short_credit_fresh(items, settled):
                    error_class = await _refresh_short_credit(symbol, on_send)
                    items = await _read_short_credit(symbol)
                    if (
                        not error_class
                        and items
                        and not _short_credit_fresh(items, settled)
                    ):
                        error_class = "SettledDataUnavailable"
    except Exception as exc:  # Source/DB boundary: return only the exception class.
        error_class = error_class or type(exc).__name__

    status: ContextStatus
    if error_class:
        status = "stale" if items else "not_confirmed"
    elif fundamentals:
        status = "ok" if any(item["items"] for item in items) else "confirmed_none"
    else:
        status = "ok" if items else "confirmed_none"
    time_key = "fetched_at" if fundamentals else "provider_updated_at"
    basis_time = max(
        (datetime.fromisoformat(item[time_key]) for item in items), default=None
    )
    return LatestContextPart(
        status=status,
        items=items,
        source=source,
        basis_time=basis_time,
        error_class=error_class,
    ), calls


async def read_symbol_extras(
    symbol: str, market: str, now: datetime
) -> tuple[tuple[LatestContextPart, int], tuple[LatestContextPart, int]]:
    fundamentals, short_credit = await asyncio.gather(
        _symbol_part(symbol, market, now, fundamentals=True),
        _symbol_part(symbol, market, now, fundamentals=False),
    )
    return fundamentals, short_credit

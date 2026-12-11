"""hk 8471 — the stored quote shown beside an order preview (SELECT only).

The newest stored closed 1m bar of the plan's venue, with the time we first
received it. No live broker quote is read. A bar older than the lookback, a
backfilled bar or an unreadable table yields ``None`` with a closed reason,
never a stand-in price.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans.v2 import plain

logger = logging.getLogger(__name__)

LOOKBACK = timedelta(days=7)

_LIVE_ROWS = "batch_id NOT LIKE '%backfill%' AND batch_id NOT LIKE 'promote-%'"


def _equity(table: str, venues: str, venue_column: str = "venue") -> str:
    return f"""
    SELECT time AS bar_start, close, retrieved_at AS first_received_at,
           {venue_column} AS venue, source
      FROM {table}_evidence
     WHERE symbol = :symbol AND {venue_column} IN ({venues})
       AND time >= :since AND {_LIVE_ROWS}
     ORDER BY time DESC, {venue_column}
     LIMIT 1
    """


_UPBIT = """
    SELECT c.time AS bar_start, c.close,
           GREATEST(c.ingested_at, COALESCE(c.source_event_at, c.ingested_at))
               AS first_received_at,
           i.venue, c.source
      FROM public.crypto_candles_1m c
      JOIN public.crypto_instruments i ON i.id = c.instrument_id
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = :symbol
       AND c.is_closed AND c.time >= :since
     ORDER BY c.time DESC
     LIMIT 1
    """

#: Level-plan market -> (table label, statement). The demo-only crypto market is
#: priced from a demo host and has no stored minute table here.
_QUERIES: dict[str, tuple[str, str]] = {
    "kr": ("public.kr_candles_1m", _equity("public.kr_candles_1m", "'KRX'")),
    "kr_nxt": ("public.kr_candles_1m", _equity("public.kr_candles_1m", "'NTX'")),
    "us": (
        "public.us_candles_1m",
        _equity("public.us_candles_1m", "'NASD', 'NYSE', 'AMEX'", "exchange"),
    ),
    "us_day": (
        "public.us_candles_1m",
        _equity("public.us_candles_1m", "'TOSS_INTEGRATED', 'KIS_DAY'", "exchange"),
    ),
    "upbit": ("public.crypto_candles_1m", _UPBIT),
}


async def read_stored_quote(
    db: AsyncSession, *, market: str, symbol: str, now: datetime
) -> tuple[dict[str, Any] | None, str | None]:
    """``(quote, None)`` or ``(None, reason)``."""
    query = _QUERIES.get(market)
    if query is None:
        return None, "quote_source_unsupported"
    table, statement = query
    try:
        # A savepoint: a failed read must not poison the caller's transaction.
        async with db.begin_nested():
            row = (
                await db.execute(
                    text(statement), {"symbol": symbol, "since": now - LOOKBACK}
                )
            ).first()
    except Exception as exc:  # noqa: BLE001 - the quote is context, never a gate
        logger.warning("order request quote read failed: %s", type(exc).__name__)
        return None, "quote_read_failed"
    if row is None:
        return None, "no_recent_stored_quote"
    return {
        "price": plain(row.close),
        "basis": "minute_bar_close",
        "bar_start": row.bar_start.isoformat(),
        "first_received_at": row.first_received_at.isoformat(),
        "venue": row.venue,
        "source": row.source,
        "table": table,
    }, None

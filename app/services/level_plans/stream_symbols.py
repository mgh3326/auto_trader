"""Read-only Binance Spot Demo collector symbol source."""

from __future__ import annotations

from sqlalchemy import text

from app.core.db import AsyncSessionLocal
from app.services.level_plans.vocabulary import live_batch_predicate

BINANCE_FALLBACK_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")

_LATEST_BATCH = text(
    f"""
    SELECT id
      FROM public.level_plan_batches
     WHERE market = 'binance' AND {live_batch_predicate()}
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
    """
)
_PLAN_SYMBOLS = text(
    """
    SELECT symbol
      FROM public.level_plans
     WHERE batch_id = :batch_id AND state IN ('active', 'watch')
     ORDER BY symbol
    """
)
_WATCHLIST_PRESENT = text(
    "SELECT to_regclass('public.operator_watchlist_current') IS NOT NULL"
)
_WATCHLIST_SYMBOLS = text(
    """
    SELECT symbol
      FROM public.operator_watchlist_current
     WHERE market = 'binance'
     ORDER BY symbol
    """
)


async def read_binance_stream_symbols() -> tuple[str, ...]:
    """Latest plan active/watch rows plus the current Binance watchlist rows."""
    async with AsyncSessionLocal() as session:
        batch = (await session.execute(_LATEST_BATCH)).first()
        symbols = set()
        if batch is not None:
            rows = await session.execute(_PLAN_SYMBOLS, {"batch_id": batch.id})
            symbols.update(row.symbol for row in rows)
        if (await session.execute(_WATCHLIST_PRESENT)).scalar_one():
            rows = await session.execute(_WATCHLIST_SYMBOLS)
            symbols.update(row.symbol for row in rows)
    return tuple(sorted(symbols))


__all__ = ["BINANCE_FALLBACK_SYMBOLS", "read_binance_stream_symbols"]

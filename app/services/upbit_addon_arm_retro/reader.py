"""SELECT-only reads for the Upbit add-on arm retrospective (hk 8495).

The caller owns a ``REPEATABLE READ READ ONLY`` snapshot. Minute bars come from
``public.crypto_candles_1m`` (Upbit spot) with their first receipt, and only
those received by the evaluation instant; the per-decision receipt deadline is
applied by :mod:`.rules`.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
from app.services.execution_ledger.supersede import supersede_provisional
from app.services.upbit_addon_arm_retro.rules import Bar

_BARS = text("""
    SELECT i.venue_symbol AS symbol, c.time AS start,
           greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
               AS received_at,
           c.open, c.high, c.low, c.close
      FROM public.crypto_instruments i
      JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
     WHERE i.venue = 'upbit' AND i.product = 'spot'
       AND i.venue_symbol = ANY(CAST(:symbols AS text[]))
       AND c.time >= :start AND c.time < :end
       AND greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
           <= :evaluated_at
       AND c.is_closed AND c.base_volume > 0
     ORDER BY i.venue_symbol, c.time
""")

#: A websocket row is covered by an authoritative row of the same order, which
#: may be stamped before the window opens.
_AUTHORITY_LOOKBACK = timedelta(days=2)


@dataclass(frozen=True, slots=True)
class RealFill:
    ledger_id: int
    symbol: str
    side: str
    filled_at: datetime
    quantity: Decimal
    price: Decimal
    notional_krw: Decimal
    fee_krw: Decimal | None
    source: str


async def read_bars(
    db: AsyncSession,
    symbols: Collection[str],
    *,
    start: datetime,
    end: datetime,
    evaluated_at: datetime,
) -> dict[str, dict[datetime, Bar]]:
    result = await db.execute(
        _BARS,
        {
            "symbols": sorted(symbols),
            "start": start,
            "end": end,
            "evaluated_at": evaluated_at,
        },
    )
    bars: dict[str, dict[datetime, Bar]] = {symbol: {} for symbol in symbols}
    for row in result.mappings().all():
        bars[row["symbol"]][row["start"]] = Bar(
            row["start"],
            row["received_at"],
            row["open"],
            row["high"],
            row["low"],
            row["close"],
        )
    return bars


async def read_real_fills(
    db: AsyncSession,
    symbols: Collection[str],
    *,
    start: datetime,
    end: datetime,
) -> list[RealFill]:
    """In-effect Upbit live fills of these KRW markets filled in ``[start, end]``."""
    # Upbit rows store the base ("BTC"); older writers may keep the market.
    markets = {symbol.removeprefix("KRW-"): symbol for symbol in symbols}
    statement = (
        select(ExecutionLedger)
        .where(
            ExecutionLedger.broker == "upbit",
            ExecutionLedger.account_mode == "live",
            ExecutionLedger.currency == "KRW",
            ExecutionLedger.symbol.in_(sorted(markets) + sorted(markets.values())),
            ExecutionLedger.filled_at >= start - _AUTHORITY_LOOKBACK,
            execution_ledger_in_effect(),
        )
        .order_by(ExecutionLedger.filled_at, ExecutionLedger.id)
    )
    rows = (await db.scalars(statement)).all()
    kept, _ = supersede_provisional(rows)
    fills = []
    for row in kept:
        if not start <= row.filled_at <= end:
            continue
        # An opening seed states a position; it is not a fill.
        if row.source == "manual_import" and row.broker_order_id.startswith("SEED-"):
            continue
        fills.append(
            RealFill(
                ledger_id=row.id,
                symbol=markets.get(row.symbol, row.symbol),
                side=row.side,
                filled_at=row.filled_at,
                quantity=row.filled_qty,
                price=row.filled_price,
                notional_krw=row.filled_notional,
                fee_krw=None if row.fee_basis == "not_provided" else row.fee_amount,
                source=row.source,
            )
        )
    return fills

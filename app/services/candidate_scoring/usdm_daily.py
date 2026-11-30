"""Store Binance USD-M daily bars for candidate scoring (hk 7584).

Nothing else wrote ``crypto_candles_1d`` rows with ``venue=binance`` and
``product=usdm_futures``, so the Binance boards had no stored input. This
module writes the closed bars that ``app.services.brokers.binance
.usdm_daily_klines`` fetches. It writes only through the daily-candle
repository, which is the one writer of that table, and it never schedules
anything. The collector CLI is ``scripts/collect_binance_usdm_daily.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.brokers.binance.usdm_daily_klines import UsdmDailyBar
from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
)

VENUE = "binance"
PRODUCT = "usdm_futures"
PARTITION = "binance"
SOURCE = "binance_usdm_demo_klines"

__all__ = ["store_usdm_daily"]


async def _ensure_instrument(
    session: AsyncSession, symbol: str, base_asset: str
) -> int:
    identity = {"venue": VENUE, "product": PRODUCT, "symbol": symbol}
    await session.execute(
        text(
            """
            INSERT INTO public.crypto_instruments
                (venue, product, venue_symbol, base_asset, quote_asset, status)
            VALUES (:venue, :product, :symbol, :base, 'USDT', 'active')
            ON CONFLICT (venue, product, venue_symbol) DO NOTHING
            """
        ),
        {**identity, "base": base_asset},
    )
    result = await session.execute(
        text(
            """
            SELECT id FROM public.crypto_instruments
            WHERE venue = :venue AND product = :product AND venue_symbol = :symbol
            """
        ),
        identity,
    )
    return int(result.scalar_one())


async def store_usdm_daily(
    session: AsyncSession,
    bars: Mapping[str, Sequence[UsdmDailyBar]],
    *,
    fetch_started_at: datetime,
) -> int:
    """Write closed bars through the daily-candle repository.

    The caller owns the transaction. Re-running the same bars keeps the stored
    close (the repository's conflict policy). Returns the number of bars
    submitted. The repository's batch write does not report inserted rows, so
    verify a write by counting the stored rows, not by this return value.
    """
    repository = DailyCandlesRepository(session=session)
    submitted = 0
    for symbol, rows in sorted(bars.items()):
        if not rows:
            continue
        instrument_id = await _ensure_instrument(session, symbol, rows[0].base_asset)
        submitted += len(rows)
        await repository.upsert_crypto_rows_by_instrument_id(
            instrument_id=instrument_id,
            rows=[
                DailyCandleRow(
                    time_utc=bar.open_time,
                    symbol=symbol,
                    partition=PARTITION,
                    open=float(bar.open),
                    high=float(bar.high),
                    low=float(bar.low),
                    close=float(bar.close),
                    adj_close=None,
                    volume=float(bar.base_volume),
                    value=float(bar.quote_volume),
                    source=SOURCE,
                    fetch_started_at=fetch_started_at,
                )
                for bar in rows
            ],
        )
    return submitted

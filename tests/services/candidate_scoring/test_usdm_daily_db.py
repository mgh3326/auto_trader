"""CI PostgreSQL check: stored USD-M daily bars feed Binance discovery (hk 7584)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.services.brokers.binance.usdm_daily_klines import UsdmDailyBar
from app.services.candidate_scoring.inputs import _binance_buy_symbols
from app.services.candidate_scoring.usdm_daily import store_usdm_daily

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SYMBOL = "HK7584USDT"


def _bars(start: datetime, count: int) -> list[UsdmDailyBar]:
    return [
        UsdmDailyBar(
            symbol=SYMBOL,
            base_asset="HK7584",
            open_time=start + timedelta(days=index),
            close_time=start + timedelta(days=index + 1, milliseconds=-1),
            open=Decimal(100 + index),
            high=Decimal(101 + index),
            low=Decimal(99 + index),
            close=Decimal(100 + index),
            base_volume=Decimal(10),
            quote_volume=Decimal(1000 + index),
        )
        for index in range(count)
    ]


async def test_store_is_idempotent_and_feeds_binance_discovery(db_session):
    start = datetime.now(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=40)
    bars = {SYMBOL: _bars(start, 30)}
    started = datetime.now(UTC) - timedelta(hours=1)

    async def _stored_bars() -> int:
        return (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM public.crypto_candles_1d c "
                    "JOIN public.crypto_instruments i ON i.id = c.instrument_id "
                    "WHERE i.venue = 'binance' AND i.product = 'usdm_futures' "
                    "AND i.venue_symbol = :symbol"
                ),
                {"symbol": SYMBOL},
            )
        ).scalar_one()

    try:
        await store_usdm_daily(db_session, bars, fetch_started_at=started)
        assert await _stored_bars() == 30
        # Re-running the same closed bars keeps the stored rows unchanged.
        await store_usdm_daily(db_session, bars, fetch_started_at=started)
        assert await _stored_bars() == 30
        # The cutoff is taken after the write so the bars are known before it.
        cutoff = datetime.now(UTC)
        assert SYMBOL in await _binance_buy_symbols(db_session, cutoff)
        instrument = (
            await db_session.execute(
                text(
                    "SELECT venue, product, quote_asset FROM public.crypto_instruments "
                    "WHERE venue_symbol = :symbol"
                ),
                {"symbol": SYMBOL},
            )
        ).one()
        assert tuple(instrument) == ("binance", "usdm_futures", "USDT")
    finally:
        await db_session.rollback()

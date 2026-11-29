"""hk 7424 — a crypto daily bar stored from a float reads back as its provider decimal.

Database test: runs in CI. Before the bind fix, 57.6 was stored as
57.60000000000000142108547152020037174224853515625 and retro/v1 served that text.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.crypto_instruments import CryptoInstrument
from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
)


@pytest.mark.asyncio
async def test_crypto_daily_float_bar_is_stored_as_its_decimal_text(
    db_session: AsyncSession,
) -> None:
    inst = CryptoInstrument(
        venue="upbit",
        product="spot",
        venue_symbol="KRW-HK7424WLFI",
        base_asset="WLFI",
        quote_asset="KRW",
        status="active",
    )
    db_session.add(inst)
    await db_session.flush()

    repo = DailyCandlesRepository(session=db_session)
    row = DailyCandleRow(
        time_utc=dt.datetime(2026, 11, 29, tzinfo=dt.UTC),
        symbol="KRW-HK7424WLFI",
        partition="upbit_krw",
        open=57.6,
        high=57.6,
        low=57.6,
        close=57.6,
        adj_close=None,
        volume=1.0,
        value=57.6,
        source="upbit",
    )
    await repo.upsert_rows(market=MarketKey.CRYPTO, rows=[row])

    stored = (
        await db_session.execute(
            text(
                "SELECT close::text AS close_text, open::text AS open_text "
                "FROM crypto_candles_1d WHERE instrument_id = :i"
            ),
            {"i": inst.id},
        )
    ).one()
    assert stored.close_text == "57.6"
    assert stored.open_text == "57.6"

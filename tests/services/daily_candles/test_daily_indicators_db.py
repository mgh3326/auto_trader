"""PostgreSQL contract for daily indicator revision history (CI only)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
)
from app.services.daily_indicators import build_daily_indicators, read_daily_indicators

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "market,venue", [(MarketKey.KR, "KRX"), (MarketKey.US, "NASD")]
)
async def test_revised_input_appends_and_preserves_as_known_row(
    db_session, market, venue
):
    symbol = f"Z8738{uuid4().hex[:6].upper()}"
    bar_time = datetime(2026, 11, 20, tzinfo=UTC)
    session = bar_time.date()
    now = datetime(2026, 11, 23, tzinfo=UTC)
    repo = DailyCandlesRepository(session=db_session)
    bar = DailyCandleRow(
        time_utc=bar_time,
        symbol=symbol,
        partition=venue,
        open=100,
        high=103,
        low=98,
        close=101,
        adj_close=None,
        volume=1000,
        value=101000,
        source="kis",
    )
    await repo.upsert_rows(market=market, rows=[bar])
    assert (
        await build_daily_indicators(
            db_session, market, session, now=now, symbols=[symbol]
        )
        == 1
    )
    assert (
        await build_daily_indicators(
            db_session, market, session, now=now, symbols=[symbol]
        )
        == 0
    )

    before = await db_session.scalar(text("SELECT clock_timestamp()"))
    (old,) = await read_daily_indicators(db_session, market, [symbol], session, before)
    await repo.upsert_rows(market=market, rows=[replace(bar, close=102)])
    assert (
        await build_daily_indicators(
            db_session, market, session, now=now, symbols=[symbol]
        )
        == 1
    )

    (historical,) = await read_daily_indicators(
        db_session, market, [symbol], session, before
    )
    (latest,) = await read_daily_indicators(
        db_session, market, [symbol], session, before + timedelta(seconds=10)
    )
    assert historical["input_fingerprint"] == old["input_fingerprint"]
    assert historical["close"] == 101
    assert latest["input_fingerprint"] != old["input_fingerprint"]
    assert latest["close"] == 102
    assert (
        await read_daily_indicators(
            db_session, market, [symbol], session, old["computed_at"]
        )
        == []
    )

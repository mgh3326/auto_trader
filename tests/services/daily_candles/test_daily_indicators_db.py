"""PostgreSQL contract for daily indicator revision history (CI only)."""

import importlib.util
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.mcp_server.tooling.market_data_indicators import _compute_indicators
from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
)
from app.services.daily_indicators import (
    build_daily_indicators,
    read_daily_indicators,
    refresh_daily_indicators,
)
from app.services.kr_signals import rules
from app.services.kr_signals.definitions import DEFINITIONS_V1, HIGH52, VOL
from app.services.kr_signals.pipeline import session_window
from app.services.market_events.session_calendar import trading_sessions_in_range

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def indicator_table(db_session):
    migration = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261211_hk8738_daily_indicators.py"
    )
    spec = importlib.util.spec_from_file_location("hk8738_daily_indicators", migration)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def install(connection):
        connection.execute(text("SELECT pg_advisory_xact_lock(8738)"))
        if not connection.scalar(
            text("SELECT to_regclass('public.daily_indicators') IS NOT NULL")
        ):
            with Operations.context(MigrationContext.configure(connection)):
                module.upgrade()

    connection = await db_session.connection()
    await connection.run_sync(install)
    return module


@pytest.mark.parametrize(
    "market,venue", [(MarketKey.KR, "KRX"), (MarketKey.US, "NASD")]
)
async def test_revised_input_appends_and_preserves_as_known_row(
    db_session, indicator_table, market, venue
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
    days = trading_sessions_in_range(market, session - timedelta(days=410), session)[
        -255:
    ]
    history = [
        replace(
            bar,
            time_utc=datetime.combine(day, bar_time.time(), UTC),
            close=float(98 + (index % 5)),
            volume=float(1000 + index),
        )
        for index, day in enumerate(days[:-1])
    ] + [bar]
    await repo.upsert_rows(market=market, rows=history)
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
    frame = pd.DataFrame(
        [
            {"close": item.close, "high": item.high, "low": item.low}
            for item in history[-250:]
        ]
    )
    mcp = _compute_indicators(frame, ["rsi", "atr", "sma"])
    assert old["rsi14"] == mcp["rsi"]["14"]
    assert old["atr14"] == mcp["atr"]["14"]
    for period in (20, 60, 120, 200):
        assert old[f"sma{period}"] == mcp["sma"][str(period)]

    if market == MarketKey.KR:
        inputs = rules.SymbolInput(
            symbol,
            {
                item.time_utc.date(): rules.Bar(
                    session=item.time_utc.date(),
                    **{
                        key: Decimal(str(getattr(item, key)))
                        for key in ("open", "high", "low", "close", "volume")
                    },
                )
                for item in history
            },
        )
        sessions = session_window(session)
        high = rules.evaluate_high52(inputs, sessions, DEFINITIONS_V1[HIGH52]).values
        volume = rules.evaluate_vol(inputs, sessions, DEFINITIONS_V1[VOL]).values
        assert high is not None and volume is not None
        assert old["high52"] == float(high["high_window"])
        assert old["days_since_high52"] == high["days_since_high"]
        assert old["volume_ratio20"] == float(volume["ratio"])

    await repo.upsert_rows(market=market, rows=[replace(bar, close=102)])
    assert (
        await refresh_daily_indicators(
            db_session, market, date(2026, 11, 23), now=now, symbols=[symbol]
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

    def downgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            indicator_table.downgrade()

    with pytest.raises(DBAPIError, match="daily indicator snapshots exist"):
        async with db_session.begin_nested():
            connection = await db_session.connection()
            await connection.run_sync(downgrade)

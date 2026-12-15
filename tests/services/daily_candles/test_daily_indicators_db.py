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
    now = datetime(2026, 11, 24, tzinfo=UTC)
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
    assert round(float(old["rsi14"]), 2) == mcp["rsi"]["14"]
    assert float(old["atr14"]) == mcp["atr"]["14"]
    for period in (20, 60, 120, 200):
        assert float(old[f"sma{period}"]) == pytest.approx(mcp["sma"][str(period)])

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
        assert old["high52"] == Decimal(high["high_window"])
        assert old["days_since_high52"] == high["days_since_high"]
        assert old["volume_ratio20"].quantize(Decimal("0.0001")) == Decimal(
            volume["ratio"]
        )

    await repo.upsert_rows(market=market, rows=[replace(bar, close=102)])
    assert (
        await refresh_daily_indicators(
            db_session, market, date(2026, 11, 23), now=now, symbols=[symbol]
        )
        >= 1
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


@pytest.mark.parametrize(
    "arrival", ["missing_candle", "official_only", "missing_target"]
)
async def test_refresh_replays_first_arrival_without_candle_revision(
    db_session, indicator_table, arrival
):
    from app.services.krx_official_daily.store import insert_official_daily

    symbol = uuid4().hex[:6].upper()
    session = date(2026, 11, 20)
    next_session = date(2026, 11, 23)
    now = datetime(2026, 11, 24, tzinfo=UTC)
    sessions = trading_sessions_in_range("kr", date(2026, 9, 1), session)[-23:]
    bars = [
        DailyCandleRow(
            time_utc=datetime(day.year, day.month, day.day, tzinfo=UTC),
            symbol=symbol,
            partition="KRX",
            open=100,
            high=104,
            low=98,
            close=102,
            adj_close=None,
            volume=1000,
            value=102000,
            source="kis",
        )
        for day in sessions
    ]
    affected_day = sessions[-5]
    repo = DailyCandlesRepository(session=db_session)
    if arrival in {"missing_candle", "missing_target"}:
        missing_bar = bars.pop(-5 if arrival == "missing_candle" else -1)
    await repo.upsert_rows(market=MarketKey.KR, rows=bars)
    await db_session.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    if arrival == "missing_target":
        before = await db_session.scalar(text("SELECT clock_timestamp()"))
        assert (
            await read_daily_indicators(db_session, "kr", [symbol], session, before)
            == []
        )
        await repo.upsert_rows(market=MarketKey.KR, rows=[missing_bar])
        assert (
            await refresh_daily_indicators(
                db_session, "kr", next_session, now=now, symbols=[symbol]
            )
            >= 1
        )
        after = await db_session.scalar(text("SELECT clock_timestamp()"))
        (late,) = await read_daily_indicators(
            db_session, "kr", [symbol], session, after
        )
        assert late["close"] == 102
        return
    assert (
        await build_daily_indicators(
            db_session, "kr", session, now=now, symbols=[symbol]
        )
        == 1
    )

    prior = await db_session.scalar(text("SELECT clock_timestamp()"))
    (old,) = await read_daily_indicators(db_session, "kr", [symbol], session, prior)
    if arrival == "missing_candle":
        assert old["missing_reasons"]["volume_ratio20"] == "missing_session_bar"
        assert await repo.upsert_rows(market=MarketKey.KR, rows=[missing_bar]) == 1
    else:
        assert old["volume_ratio20"] == 1
        assert (
            await insert_official_daily(
                db_session,
                rows=[
                    {
                        "symbol": symbol,
                        "session_date": affected_day,
                        "market": "kospi",
                        "open_price": 100,
                        "close_price": 103,
                        "source": "krx_openapi",
                    }
                ],
                first_received_at=prior,
            )
            == 1
        )
        result = await repo.reconcile_kr_with_official(
            start=affected_day, end=affected_day
        )
        assert result.corrected == 0
    assert not await db_session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM public.kr_candles_1d_revisions WHERE symbol = :symbol)"
        ),
        {"symbol": symbol},
    )
    assert (
        await refresh_daily_indicators(
            db_session, "kr", next_session, now=now, symbols=[symbol]
        )
        >= 1
    )
    assert (
        await refresh_daily_indicators(
            db_session, "kr", next_session, now=now, symbols=[symbol]
        )
        == 0
    )
    (new,) = await read_daily_indicators(
        db_session, "kr", [symbol], session, prior + timedelta(seconds=10)
    )
    assert new["input_fingerprint"] != old["input_fingerprint"]
    await db_session.execute(text("SET LOCAL TIME ZONE 'Asia/Seoul'"))
    assert (
        await build_daily_indicators(
            db_session, "kr", session, now=now, symbols=[symbol]
        )
        == 0
    )
    if arrival == "missing_candle":
        assert new["volume_ratio20"] == 1
    else:
        assert new["volume_ratio20"] is None
        assert new["missing_reasons"]["volume_ratio20"] == "official_close_conflict"


async def test_incremental_probe_selects_only_changed_and_missing_symbols(
    db_session, indicator_table, monkeypatch
):
    from app.services import daily_indicators as service

    prefix = f"Z9046{uuid4().hex[:6].upper()}"
    unchanged, changed, missing = (f"{prefix}{suffix}" for suffix in "ABC")
    day = date(2026, 11, 20)
    now = datetime(2026, 11, 21, tzinfo=UTC)
    bar = DailyCandleRow(
        time_utc=datetime(2026, 11, 20, tzinfo=UTC),
        symbol=unchanged,
        partition="NASD",
        open=100,
        high=103,
        low=98,
        close=101,
        adj_close=None,
        volume=1000,
        value=101000,
        source="kis",
    )
    symbols = [unchanged, changed, missing]
    repo = DailyCandlesRepository(session=db_session)
    await repo.upsert_rows(
        market=MarketKey.US, rows=[replace(bar, symbol=symbol) for symbol in symbols]
    )
    assert (
        await build_daily_indicators(
            db_session, "us", day, now=now, symbols=[unchanged, changed]
        )
        == 2
    )
    await repo.upsert_rows(
        market=MarketKey.US, rows=[replace(bar, symbol=changed, close=102)]
    )
    built = []

    async def record(*args, **kwargs):
        built.append(kwargs["symbols"])
        return await build_daily_indicators(*args, **kwargs)

    monkeypatch.setattr(service, "build_daily_indicators", record)
    assert (
        await refresh_daily_indicators(db_session, "us", day, now=now, symbols=symbols)
        == 2
    )
    assert built == [[changed, missing]]
    # The unconditional path produces the same fingerprint for every target.
    assert (
        await build_daily_indicators(
            db_session, "us", day, now=now, symbols=symbols, dry_run=True
        )
        == 0
    )
    assert (
        await refresh_daily_indicators(db_session, "us", day, now=now, symbols=symbols)
        == 0
    )
    assert built == [[changed, missing]]

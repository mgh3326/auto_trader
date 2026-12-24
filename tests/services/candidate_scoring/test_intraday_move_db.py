"""CI PostgreSQL check for hk 7912: intraday_move reads the real minute tables.

Every object and row is created inside one transaction that is rolled back, so
a shared CI database keeps its schema and data.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring import provisional
from app.services.candidate_scoring.price_factors import Bar
from app.services.market_events.session_calendar import regular_session_bounds
from tests._research_public import adrop_relation, amove_to_public

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

VERSIONS = Path(__file__).resolve().parents[3] / "alembic" / "versions"
MIGRATIONS = (
    ("20260803_research_kr_candles.py", "hk7912_kr_minutes"),
    ("20261124_hk6145_session_minutes.py", "hk7912_session_minutes"),
    ("20261126_hk6757_kr_auction_revisions.py", "hk7912_auction_revisions"),
    ("20261127_hk6586_krx_official_daily.py", "hk7912_official_daily"),
)
KST = provisional.KST
DAY = date(2026, 11, 30)
PREVIOUS = date(2026, 11, 27)
KR_CUTOFF = datetime(2026, 11, 30, 5, tzinfo=UTC)  # 14:00 KST, KRX regular
US_CUTOFF = datetime(2026, 11, 30, 16, tzinfo=UTC)  # 11:00 ET, US regular
CRYPTO_CUTOFF = datetime(2026, 11, 30, 18, tzinfo=UTC)

KR_MINUTE = text("""
    INSERT INTO public.kr_candles_1m
        (time, session_date_kst, symbol, venue, session_segment, source,
         open, high, low, close, volume, value, retrieved_at, batch_id)
    VALUES (:time, :day, '000660', 'KRX', 'KRX_REGULAR', 'KIS',
            :close, :close, :close, :close, :volume, NULL, :received, :batch)
""")
US_MINUTE = text("""
    INSERT INTO public.us_candles_1m
        (time, session_date, symbol, exchange, session_segment, source,
         open, high, low, close, volume, value, retrieved_at, batch_id)
    VALUES (:time, :day, 'HK7912', 'NASD', 'US_REGULAR', 'KIS',
            :close, :close, :close, :close, 100, 1000, :received, :batch)
""")


def _run(sync_conn, path: str, name: str) -> None:
    spec = importlib.util.spec_from_file_location(name, VERSIONS / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        module.upgrade()


@pytest_asyncio.fixture
async def db():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            for table in (
                "research.us_candles_1m",
                "research.kr_candles_1m",
                "research.kr_auction_minute_revisions",
                "public.kr_auction_minute_revisions",
            ):
                await adrop_relation(connection, table)
            await connection.execute(
                text("DROP TABLE IF EXISTS public.krx_official_daily CASCADE")
            )
            for path, name in MIGRATIONS:
                await connection.run_sync(_run, path, name)
            await amove_to_public(connection, "kr_auction_minute_revisions")
            session = AsyncSession(
                bind=connection, join_transaction_mode="create_savepoint"
            )
            try:
                yield session
            finally:
                await session.close()
        finally:
            await connection.rollback()


def settled(day: date) -> Bar:
    moment = datetime(day.year, day.month, day.day, 20, tzinfo=KST)
    return Bar(
        Decimal("120000"),
        Decimal("120000"),
        None,
        moment,
        moment + timedelta(minutes=5),
        "kis",
    )


async def test_kr_move_reads_the_minute_rows_and_the_official_close(db):
    await db.execute(
        text("""
            INSERT INTO public.krx_official_daily
                (symbol, session_date, market, close_price, source, first_received_at)
            VALUES ('000660', :day, 'kospi', 121000, 'KRX', :received)
        """),
        {"day": PREVIOUS, "received": datetime(2026, 11, 28, 8, 30, tzinfo=KST)},
    )
    rows = (
        # A carry row (no trade) and a backfilled row are not first receipts.
        (datetime(2026, 11, 30, 4, 58, tzinfo=UTC), "999999", 0, "session-x"),
        (datetime(2026, 11, 30, 4, 56, tzinfo=UTC), "888888", 100, "backfill-x"),
        (datetime(2026, 11, 30, 4, 57, tzinfo=UTC), "123500", 100, "session-x"),
    )
    for moment, close, volume, batch in rows:
        await db.execute(
            KR_MINUTE,
            {
                "time": moment,
                "day": DAY,
                "close": Decimal(close),
                "volume": Decimal(volume),
                "received": moment + timedelta(seconds=80),
                "batch": batch,
            },
        )
    # The validation baseline is market-wide and ignores non-first receipts: a
    # promoted row from an older session and an eligible row of a symbol that is
    # not on this board both exist, and only the eligible one counts.
    for moment, day, symbol, batch in (
        (
            datetime(2026, 11, 20, 4, 57, tzinfo=UTC),
            date(2026, 11, 20),
            "000660",
            "promote-x",
        ),
        (
            datetime(2026, 11, 25, 4, 57, tzinfo=UTC),
            date(2026, 11, 25),
            "000270",
            "session-x",
        ),
    ):
        await db.execute(
            text(
                """
                INSERT INTO public.kr_candles_1m
                    (time, session_date_kst, symbol, venue, session_segment,
                     source, open, high, low, close, volume, value, retrieved_at,
                     batch_id)
                VALUES (:time, :day, :symbol, 'KRX', 'KRX_REGULAR', 'KIS',
                        1, 1, 1, 1, 100, NULL, :received, :batch)
                """
            ),
            {
                "time": moment,
                "day": day,
                "symbol": symbol,
                "received": moment + timedelta(seconds=80),
                "batch": batch,
            },
        )
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [settled(PREVIOUS)]}
    )

    observation = values["000660"]["intraday_move"]
    # The zero-volume 13:58 row is skipped; the official close is the reference.
    assert observation.event_at == datetime(2026, 11, 30, 4, 57, tzinfo=UTC)
    assert observation.value == (Decimal("123500") / Decimal("121000")) - 1
    assert observation.source == "intraday_move:KRX"
    assert evidence["symbols"]["000660"]["reason"] is None
    assert evidence["first_stored_session"] == date(2026, 11, 25)


async def test_stale_coverage_needs_a_bar_received_before_the_cutoff(db):
    # A bar of the cutoff's session that was only stored after it proves
    # nothing at the cutoff: with no bar inside the 15-minute window and no
    # admissible receipt, the factor is not_collected, not stale.
    for symbol, moment, received in (
        (
            "000100",
            datetime(2026, 11, 30, 4, 30, tzinfo=UTC),
            KR_CUTOFF + timedelta(seconds=1),
        ),
        (
            "000200",
            datetime(2026, 11, 30, 4, 30, tzinfo=UTC),
            datetime(2026, 11, 30, 4, 31, tzinfo=UTC),
        ),
        (
            "000300",
            datetime(2026, 11, 30, 4, 58, tzinfo=UTC),
            KR_CUTOFF + timedelta(seconds=1),
        ),
    ):
        await db.execute(
            text(
                """
                INSERT INTO public.kr_candles_1m
                    (time, session_date_kst, symbol, venue, session_segment,
                     source, open, high, low, close, volume, value, retrieved_at,
                     batch_id)
                VALUES (:time, :day, :symbol, 'KRX', 'KRX_REGULAR', 'KIS',
                        123500, 123500, 123500, 123500, 100, NULL, :received,
                        'session-x')
                """
            ),
            {"time": moment, "day": DAY, "symbol": symbol, "received": received},
        )
    symbols = ("000100", "000200", "000300")
    values = {symbol: {} for symbol in symbols}
    bars = {symbol: [settled(PREVIOUS)] for symbol in symbols}

    evidence = await provisional._add_intraday_move(db, "kr", KR_CUTOFF, values, bars)

    reasons = {symbol: evidence["symbols"][symbol]["reason"] for symbol in symbols}
    assert values["000100"] == {}
    assert reasons["000100"] == "not_collected"
    # A bar received in time but older than the window is stale coverage.
    assert reasons["000200"] == "stale"
    # Inside the window but written after the cutoff: the time is unproven.
    assert values["000300"] == {}
    assert reasons["000300"] == "time_unproven"


async def test_us_move_reads_the_listing_exchange_rows(db):
    await db.execute(
        text("""
            INSERT INTO public.us_symbol_universe
                (symbol, exchange, name_kr, name_en, is_active,
                 created_at, updated_at)
            VALUES ('HK7912', 'NASD', '테스트', 'Fixture', true, :seen, :seen)
        """),
        {"seen": datetime(2026, 11, 28, tzinfo=UTC)},
    )
    for offset, close in ((1, Decimal("190")), (2, Decimal("191"))):
        moment = US_CUTOFF - timedelta(minutes=offset)
        await db.execute(
            US_MINUTE,
            {
                "time": moment,
                "day": DAY,
                "close": close,
                "received": moment + timedelta(seconds=80),
                "batch": "session-us",
            },
        )
    bounds = regular_session_bounds("us", PREVIOUS)
    assert bounds is not None
    reference = Bar(
        Decimal("180"),
        Decimal("180"),
        None,
        bounds[1],
        bounds[1] + timedelta(minutes=5),
        "kis",
    )
    values = {"HK7912": {}}

    await provisional._add_intraday_move(
        db, "us", US_CUTOFF, values, {"HK7912": [reference]}
    )

    observation = values["HK7912"]["intraday_move"]
    assert observation.source == "intraday_move:NASD"
    assert observation.value == (Decimal("191") / Decimal("180")) - 1


async def test_upbit_move_reads_the_crypto_minute_rows(db):
    instrument = (
        await db.execute(
            text("""
                INSERT INTO public.crypto_instruments
                    (venue, product, venue_symbol, base_asset, quote_asset, status)
                VALUES ('upbit', 'spot', 'KRW-HK7912', 'HK7912', 'KRW', 'active')
                RETURNING id
            """)
        )
    ).scalar_one()
    moment = CRYPTO_CUTOFF - timedelta(minutes=2)
    await db.execute(
        text("""
            INSERT INTO public.crypto_candles_1m
                (instrument_id, time, open, high, low, close, base_volume,
                 is_closed, source, source_event_at, ingested_at)
            VALUES (:instrument, :time, 100, 102, 100, 102, 5, true,
                    'upbit_rest_1m', :received, :received)
        """),
        {
            "instrument": instrument,
            "time": moment,
            "received": moment + timedelta(seconds=80),
        },
    )
    completed = datetime(2026, 11, 30, tzinfo=UTC)
    reference = Bar(
        Decimal("100"),
        Decimal("100"),
        None,
        completed,
        completed + timedelta(minutes=1),
        "upbit",
    )
    values = {"KRW-HK7912": {}}

    await provisional._add_intraday_move(
        db, "upbit", CRYPTO_CUTOFF, values, {"KRW-HK7912": [reference]}
    )

    observation = values["KRW-HK7912"]["intraday_move"]
    assert observation.value == Decimal("0.02")
    assert observation.source == "intraday_move:upbit"


RSI_MINUTE = text("""
    INSERT INTO public.kr_candles_1m
        (time, session_date_kst, symbol, venue, session_segment, source,
         open, high, low, close, volume, value, retrieved_at, batch_id)
    VALUES (:time, :day, :symbol, :venue, 'KRX_REGULAR', 'KIS',
            :close, :close, :close, :close, 100, NULL, :received, :batch)
""")


async def _insert_rsi_minutes(db, minutes, *, day=DAY, batch="session-x"):
    for minute in minutes:
        await db.execute(
            RSI_MINUTE,
            {
                "time": minute.time_utc,
                "day": day,
                "symbol": minute.symbol,
                "venue": minute.venue,
                "close": minute.close,
                "received": minute.retrieved_at,
                "batch": batch,
            },
        )


async def test_rsi_5m_is_computed_from_the_minute_rows_at_the_cutoff(db):
    from datetime import timedelta as td

    from app.services.research_candles.rsi_5m import observe_day
    from tests.services.candidate_scoring.rsi_5m_fixture import (
        WAVE,
        bucket_minutes,
        session_minutes,
    )

    # 14:00 KST: the latest closed bucket starts 13:50; seventeen buckets end there.
    answered = session_minutes("000660", DAY, WAVE, open_at=(12, 30))
    # The deciding bucket's last minute is received after the cutoff.
    unproven = session_minutes("000100", DAY, WAVE[:16], open_at=(12, 30))
    unproven += bucket_minutes(
        "000100",
        datetime(2026, 11, 30, 13, 50, tzinfo=KST),
        WAVE[16],
        late={4: td(minutes=30)},
    )
    previous_day = session_minutes("000200", PREVIOUS, WAVE, open_at=(12, 30))
    # A promoted row is not a first receipt and never counts.
    promoted = bucket_minutes("000300", datetime(2026, 11, 30, 13, 50, tzinfo=KST), 100)
    await _insert_rsi_minutes(db, answered + unproven)
    await _insert_rsi_minutes(db, previous_day, day=PREVIOUS)
    await _insert_rsi_minutes(db, promoted, batch="promote-x")
    values = {symbol: {} for symbol in ("000660", "000100", "000200", "000300")}

    evidence = await provisional._add_rsi_5m(db, KR_CUTOFF, values)

    expected = next(
        row
        for row in observe_day(answered, as_of=KR_CUTOFF - td(seconds=1))
        if row.bucket_start == datetime(2026, 11, 30, 13, 50, tzinfo=KST)
    )
    assert values["000660"]["rsi_5m"].value == Decimal(str(expected.rsi))
    assert evidence["symbols"] == {
        "000660": {"reason": None, "source": "rsi_5m:KRX"},
        "000100": {"reason": "time_unproven", "source": None},
        "000200": {"reason": "stale", "source": None},
        "000300": {"reason": "not_collected", "source": None},
    }
    assert evidence["first_stored_session"] == PREVIOUS


async def test_the_first_session_is_the_earliest_eligible_row_for_kr_and_us(db):
    kr_insert = text("""
        INSERT INTO public.kr_candles_1m
            (time, session_date_kst, symbol, venue, session_segment, source,
             open, high, low, close, volume, value, retrieved_at, batch_id)
        VALUES (:time, :day, '000660', 'KRX', 'KRX_REGULAR', 'KIS',
                1, 1, 1, 1, 100, NULL, :received, :batch)
    """)
    us_insert = text("""
        INSERT INTO public.us_candles_1m
            (time, session_date, symbol, exchange, session_segment, source,
             open, high, low, close, volume, value, retrieved_at, batch_id)
        VALUES (:time, :day, 'HK7912', 'NASD', 'US_REGULAR', 'KIS',
                1, 1, 1, 1, 100, 1000, :received, :batch)
    """)
    kr_rows = (
        # The earliest row by time is a backfill, not a first receipt.
        (
            datetime(2026, 11, 10, 4, 57, tzinfo=UTC),
            date(2026, 11, 10),
            datetime(2026, 11, 10, 5, 0, tzinfo=UTC),
            "backfill-x",
        ),
        # Received after the cutoff: not eligible for this cutoff.
        (
            datetime(2026, 11, 11, 4, 57, tzinfo=UTC),
            date(2026, 11, 11),
            datetime(2026, 11, 30, 6, 0, tzinfo=UTC),
            "session-x",
        ),
        # Two eligible rows on different sessions: the earlier one wins.
        (
            datetime(2026, 11, 26, 4, 57, tzinfo=UTC),
            date(2026, 11, 26),
            datetime(2026, 11, 26, 5, 0, tzinfo=UTC),
            "session-x",
        ),
        (
            datetime(2026, 11, 27, 4, 57, tzinfo=UTC),
            date(2026, 11, 27),
            datetime(2026, 11, 27, 5, 0, tzinfo=UTC),
            "session-x",
        ),
    )
    us_rows = (
        (
            datetime(2026, 11, 10, 14, 30, tzinfo=UTC),
            date(2026, 11, 10),
            datetime(2026, 11, 10, 14, 31, tzinfo=UTC),
            "backfill-x",
        ),
        (
            datetime(2026, 11, 11, 14, 30, tzinfo=UTC),
            date(2026, 11, 11),
            datetime(2026, 11, 30, 17, 0, tzinfo=UTC),
            "session-x",
        ),
        (
            datetime(2026, 11, 26, 14, 30, tzinfo=UTC),
            date(2026, 11, 26),
            datetime(2026, 11, 26, 14, 31, tzinfo=UTC),
            "session-x",
        ),
        (
            datetime(2026, 11, 27, 14, 30, tzinfo=UTC),
            date(2026, 11, 27),
            datetime(2026, 11, 27, 14, 31, tzinfo=UTC),
            "session-x",
        ),
    )
    for moment, day, received, batch in kr_rows:
        await db.execute(
            kr_insert,
            {"time": moment, "day": day, "received": received, "batch": batch},
        )
    for moment, day, received, batch in us_rows:
        await db.execute(
            us_insert,
            {"time": moment, "day": day, "received": received, "batch": batch},
        )

    assert await provisional._first_minute_session(db, "kr", KR_CUTOFF) == date(
        2026, 11, 26
    )
    assert await provisional._first_minute_session(db, "us", US_CUTOFF) == date(
        2026, 11, 26
    )

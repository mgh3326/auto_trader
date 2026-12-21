"""Exercise hk 8937 on the disposable TimescaleDB service in PR CI."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.services.investor_flow_snapshots.repository import (
    InvestorFlowSnapshotsRepository,
    InvestorFlowSnapshotUpsert,
)
from app.services.minute_candles.repository import (
    MinuteCandleRow,
    MinuteCandlesRepository,
)
from app.services.research_candles.session_minutes_collector import (
    _KR_INSERT,
    _US_INSERT,
)

REVISION = "20261214_hk8937_minute_storage"
READER_GRANTS_REVISION = "20261214_hk8865_ft_minute_grants"
NEWS_WRITER_REVISION = "20261221_hk9626_news_grants"
MARKET_WRITER_REVISION = "20261221_hk9645_writer_grants"
EVENT_UPDATE_REVISION = "20261221_hk9648_event_updates"
KSD_UPDATE_REVISION = "20261222_hk9663_ksd_updates"
KSD_UPDATE_PARENT = "20261222_hk9658_mover_grants"
BENZINGA_UPDATE_REVISION = "20261222_hk9670_benzinga"
TOSS_MASTER_REVISION = "20261222_hk9673_toss_master"
FNGUIDE_GRANTS_REVISION = "20261222_hk9679_fnguide_grants"
WIDTHS = ("5m", "15m", "30m", "1h")
EQUITIES = (
    ("kr", "venue", "session_date_kst", "KRX", "KRX_REGULAR", "Asia/Seoul", _KR_INSERT),
    (
        "us",
        "exchange",
        "session_date",
        "NASD",
        "US_REGULAR",
        "America/New_York",
        _US_INSERT,
    ),
)
CAGGS = tuple(
    f"{market}_candles_{width}" for market, *_ in EQUITIES for width in WIDTHS
)
MINUTES = ("kr_candles_1m", "us_candles_1m", "crypto_candles_1m")
BARS = (*MINUTES, *CAGGS)
SYMBOL = "HK8937"


def migrate(direction: str, target: str) -> None:
    subprocess.run([sys.executable, "-m", "alembic", direction, target], check=True)


async def check_policies(engine, *, upgraded: bool):
    async with engine.connect() as conn:
        jobs = (
            await conn.execute(
                text("""
                SELECT hypertable_name, proc_name, config, schedule_interval, scheduled
                FROM timescaledb_information.jobs
                WHERE hypertable_schema = 'public'
                  AND (hypertable_name = ANY(:tables) OR hypertable_name LIKE '%candles_1d')
                ORDER BY hypertable_name, proc_name
            """),
                {"tables": list(BARS)},
            )
        ).all()
        retention = [
            (table, config["drop_after"])
            for table, name, config, _, scheduled in jobs
            if name == "policy_retention" and scheduled
        ]
        expected = (
            [(table, "365 days") for table in sorted(BARS)]
            if upgraded
            else [
                (table, "90 days")
                for table in sorted(set(BARS) - {"crypto_candles_1m"})
            ]
        )
        assert retention == expected, retention
        compression = [
            (table, config["compress_after"])
            for table, name, config, _, scheduled in jobs
            if name == "policy_compression" and scheduled
        ]
        assert compression == (
            [(table, "7 days") for table in sorted(MINUTES)] if upgraded else []
        ), compression
        enabled = (
            (
                await conn.execute(
                    text("""
                SELECT hypertable_name FROM timescaledb_information.hypertables
                WHERE hypertable_schema = 'public' AND hypertable_name = ANY(:tables)
                  AND compression_enabled ORDER BY hypertable_name
            """),
                    {"tables": list(MINUTES)},
                )
            )
            .scalars()
            .all()
        )
        assert enabled == (sorted(MINUTES) if upgraded else []), enabled
        grants = (
            await conn.execute(
                text("""
                SELECT c.relname, c.relacl::text, a.attname, a.attacl::text
                FROM pg_class c JOIN pg_attribute a ON c.oid = a.attrelid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relname = ANY(:tables) AND a.attnum > 0
                ORDER BY c.relname, a.attnum
            """),
                {"tables": [*BARS, "kr_candles_1m_evidence", "us_candles_1m_evidence"]},
            )
        ).all()
    print(
        f"Verified {len(retention)} retention and {len(compression)} compression policies",
        flush=True,
    )
    return [
        job for job in jobs if job[1] == "policy_refresh_continuous_aggregate"
    ], grants


async def compress(engine, stamp):
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        ids = (
            (
                await conn.execute(
                    text("""
                SELECT job_id FROM timescaledb_information.jobs
                WHERE hypertable_schema = 'public' AND hypertable_name = ANY(:tables)
                  AND proc_name = 'policy_compression'
            """),
                    {"tables": list(MINUTES)},
                )
            )
            .scalars()
            .all()
        )
        assert len(ids) == len(MINUTES), ids
        for job_id in ids:
            await conn.execute(text(f"CALL run_job({job_id})"))
        compressed = (
            (
                await conn.execute(
                    text("""
                SELECT hypertable_name FROM timescaledb_information.chunks
                WHERE hypertable_schema = 'public' AND hypertable_name = ANY(:tables)
                  AND range_start <= :stamp AND :stamp < range_end
                  AND range_end < now() - interval '7 days' AND is_compressed
            """),
                    {"tables": list(MINUTES), "stamp": stamp},
                )
            )
            .scalars()
            .all()
        )
        assert sorted(compressed) == sorted(MINUTES), compressed


async def exercise_writers(engine):
    async with engine.begin() as conn:
        stamp = await conn.scalar(
            text("""
            SELECT date_trunc('week', now(), 'UTC') - interval '21 days' + interval '15 hours'
        """)
        )
        instrument = await conn.scalar(
            text("""
            INSERT INTO public.crypto_instruments
                (venue, product, venue_symbol, base_asset, quote_asset)
            VALUES ('binance', 'spot', 'HK8937USDT', 'HK8937', 'USDT') RETURNING id
        """)
        )
    prices = {"open": 10, "high": 10, "low": 10, "close": 10, "volume": 1, "value": 10}
    crypto = MinuteCandleRow(instrument, stamp, 10, 10, 10, 10, 1, source="ci_history")
    for market, venue_col, _day_col, venue, *_ in EQUITIES:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"""
                INSERT INTO public.{market}_candles_1m
                    (time, symbol, {venue_col}, open, high, low, close, volume, value)
                VALUES (:stamp, :symbol, :venue, 10, 10, 10, 10, 1, 10)
            """),
                {"stamp": stamp, "symbol": SYMBOL, "venue": venue},
            )
    async with AsyncSession(engine) as session, session.begin():
        assert (
            await MinuteCandlesRepository(session=session).insert_rows(rows=[crypto])
            == 1
        )

    await compress(engine, stamp)
    late = stamp + timedelta(minutes=1)
    for market, venue_col, _day_col, venue, *_ in EQUITIES:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL ROLE at_marketdata_writer"))
            insert = text(f"""
                INSERT INTO public.{market}_candles_1m
                    (time, symbol, {venue_col}, open, high, low, close, volume, value, batch_id)
                VALUES (:stamp, :symbol, :venue, 20, 20, 20, 20, 1, 20, 'backfill-ci')
                ON CONFLICT (time, symbol, {venue_col}) DO NOTHING RETURNING time
            """)
            params = {"stamp": stamp, "symbol": SYMBOL, "venue": venue}
            assert await conn.scalar(insert, params) is None
            params["stamp"] = late
            assert await conn.scalar(insert, params) == late
            assert await conn.scalar(insert, params) is None
    async with AsyncSession(engine) as session, session.begin():
        await session.execute(text("SET LOCAL ROLE at_marketdata_writer"))
        repo = MinuteCandlesRepository(session=session)
        assert await repo.insert_rows(rows=[replace(crypto, close=9, low=9)]) == 0
        assert await repo.insert_rows(rows=[replace(crypto, time_utc=late)]) == 1
        assert await repo.insert_rows(rows=[replace(crypto, time_utc=late)]) == 0

    await compress(engine, stamp)
    async with AsyncSession(engine) as session, session.begin():
        repo = MinuteCandlesRepository(session=session)
        corrected = replace(crypto, close=9, low=9, source="binance_sdk_ws")
        assert await repo.upsert_rows(rows=[corrected]) == 1
        assert await repo.upsert_rows(rows=[replace(corrected, close=8, low=8)]) == 0
        close = await session.scalar(
            text("""
            SELECT close FROM public.crypto_candles_1m
            WHERE instrument_id = :instrument AND time = :stamp
        """),
            {"instrument": instrument, "stamp": stamp},
        )
        assert close == 9

    bridged = stamp + timedelta(minutes=2)
    for market, venue_col, day_col, venue, segment, zone, direct in EQUITIES:
        receipt = dict(
            time_utc=stamp,
            symbol=SYMBOL,
            venue=venue,
            session_date=stamp.astimezone(ZoneInfo(zone)).date(),
            session_segment=segment,
            source="KIS",
            batch_id="direct-ci",
            retrieved_at=stamp + timedelta(minutes=6),
            **prices,
        )
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL ROLE at_marketdata_writer"))
            assert (await conn.execute(direct, receipt)).rowcount == 1
            assert (await conn.execute(direct, receipt)).rowcount == 0
        await compress(engine, stamp)
        async with engine.begin() as conn:
            # Cover bridge enrichment of an existing cache key, a new key, and
            # an earlier genuine receipt for the rollback owner's UPDATE.
            for minute, price in ((late, 30), (bridged, 40), (stamp, 10)):
                await conn.execute(
                    text(f"""
                    INSERT INTO research.{market}_candles_1m
                        (time_utc, symbol, venue, {day_col}, session_segment, source,
                         retrieved_at, batch_id, open, high, low, close, volume, value)
                    VALUES (:time_utc, :symbol, :venue, :session_date, :session_segment, :source,
                            :retrieved_at, 'bridge-ci', :close, :close, :close, :close, :volume, :value)
                """),
                    receipt
                    | {
                        "time_utc": minute,
                        "close": price,
                        "retrieved_at": stamp + timedelta(minutes=5),
                    },
                )
            rows = (
                await conn.execute(
                    text(f"""
                    SELECT time, close, batch_id FROM public.{market}_candles_1m_evidence
                    WHERE symbol = :symbol AND {venue_col} = :venue ORDER BY time
                """),
                    receipt,
                )
            ).all()
            assert rows == [
                (stamp, 10, "direct-ci"),
                (late, 30, "bridge-ci"),
                (bridged, 40, "bridge-ci"),
            ], rows

    await compress(engine, stamp)
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(
            "SET timescaledb.max_tuples_decompressed_per_dml_transaction = 1"
        )
        try:
            await raw.driver_connection.execute(
                Path("tests/fixtures/hk8715_rollback_minutes.sql").read_text()
            )
            assert (
                await raw.driver_connection.fetchval(
                    "SHOW timescaledb.max_tuples_decompressed_per_dml_transaction"
                )
                == "1"
            )
        except BaseException:
            await raw.driver_connection.execute("ROLLBACK")
            raise
        finally:
            await raw.driver_connection.execute(
                "RESET timescaledb.max_tuples_decompressed_per_dml_transaction"
            )
    await compress(engine, stamp)
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        for market, *_ in EQUITIES:
            batch = await conn.scalar(
                text(f"""
                SELECT batch_id FROM public.{market}_candles_1m_evidence
                WHERE time = :stamp AND symbol = :symbol
            """),
                {"stamp": stamp, "symbol": SYMBOL},
            )
            assert batch == "bridge-ci", batch
            # Use the real aggregate definitions with a window covering all
            # eight bucket alignments, including US hourly at :30.
            for width in WIDTHS:
                table = f"public.{market}_candles_{width}"
                await conn.execute(
                    text(f"""
                    CALL refresh_continuous_aggregate(
                        '{table}', CAST(:start AS timestamptz), CAST(:end AS timestamptz))
                """),
                    {
                        "start": stamp - timedelta(hours=2),
                        "end": stamp + timedelta(hours=2),
                    },
                )
                row = (
                    await conn.execute(
                        text(f"""
                    SELECT open, close, volume FROM {table} WHERE symbol = :symbol
                """),
                        {"symbol": SYMBOL},
                    )
                ).one()
                assert row == (10, 40, 3), (table, row)
    print(
        "Verified compressed late writes, guarded and owner updates, evidence, and all eight refreshes",
        flush=True,
    )
    return stamp


async def exercise_news_writer(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = 'fillwire_marketdata_login'
                ) THEN
                    CREATE ROLE fillwire_marketdata_login LOGIN INHERIT
                        NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                END IF;
            END $$;
        """)
        )
        await conn.execute(
            text("""
            GRANT at_marketdata_writer TO fillwire_marketdata_login
                WITH ADMIN FALSE, INHERIT TRUE, SET TRUE
        """)
        )

    migrate("upgrade", NEWS_WRITER_REVISION)
    suffix = uuid4().hex
    kr_url = f"https://ci.invalid/hk9626/{suffix}/kr"
    us_url = f"https://ci.invalid/hk9626/{suffix}/us"
    symbol = f"CI{suffix[:16]}"

    async with engine.begin() as conn:
        us_article_id = await conn.scalar(
            text("""
                INSERT INTO public.news_articles (url, title, market, scraped_at, created_at)
                VALUES (:url, 'CI US article', 'us', now(), now())
                RETURNING id
            """),
            {"url": us_url},
        )

    async with engine.begin() as conn:
        await conn.execute(
            text("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = 'hk9626_ci_app'
                ) THEN
                    CREATE ROLE hk9626_ci_app NOLOGIN NOSUPERUSER;
                END IF;
            END $$;
        """)
        )
        await conn.execute(
            text(
                "GRANT SELECT (id), UPDATE (title) "
                "ON public.news_articles TO hk9626_ci_app"
            )
        )

    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await conn.execute(text("SET LOCAL ROLE hk9626_ci_app"))
            result = await conn.execute(
                text(
                    "UPDATE public.news_articles SET title = 'CI US edit' WHERE id = :id"
                ),
                {"id": us_article_id},
            )
            assert result.rowcount == 1, result.rowcount
        finally:
            await transaction.rollback()

    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
        identity = (await conn.execute(text("SELECT current_user, session_user"))).one()
        assert identity[0] == "fillwire_marketdata_login", identity
        kr_article_id = await conn.scalar(
            text("""
                INSERT INTO public.news_articles (url, title, market, scraped_at, created_at)
                VALUES (:url, 'CI KR article', 'kr', now(), now())
                RETURNING id
            """),
            {"url": kr_url},
        )
        retry_id = await conn.scalar(
            text("""
                INSERT INTO public.news_articles (url, title, market, scraped_at, created_at)
                VALUES (:url, 'CI KR retry', 'kr', now(), now())
                ON CONFLICT (url) DO UPDATE SET title = EXCLUDED.title
                RETURNING id
            """),
            {"url": kr_url},
        )
        assert retry_id == kr_article_id

        relevance_insert = text("""
            INSERT INTO public.symbol_news_relevance
                (article_id, market, symbol, feed_source, first_seen_at, hints,
                 created_at, updated_at)
            VALUES (:article_id, 'kr', :symbol, 'hk9626_ci', now(), '{}'::jsonb,
                    now(), now())
            ON CONFLICT (article_id, market, symbol) DO NOTHING
        """)
        relevance_params = {"article_id": kr_article_id, "symbol": symbol}
        assert (await conn.execute(relevance_insert, relevance_params)).rowcount == 1
        assert (await conn.execute(relevance_insert, relevance_params)).rowcount == 0

        related_insert = text("""
            INSERT INTO public.news_article_related_symbols
                (article_id, market, symbol, source, created_at)
            VALUES (:article_id, 'kr', :symbol, 'hk9626_ci', now())
            ON CONFLICT (article_id, market, symbol, source) DO NOTHING
        """)
        related_params = {"article_id": kr_article_id, "symbol": symbol}
        assert (await conn.execute(related_insert, related_params)).rowcount == 1
        assert (await conn.execute(related_insert, related_params)).rowcount == 0

    async def expect_scope_rejection(statement: str, params: dict[str, object]) -> None:
        try:
            async with engine.begin() as conn:
                await conn.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
                await conn.execute(text(statement), params)
        except DBAPIError as exc:
            assert "at_marketdata_writer may" in str(exc), str(exc)
        else:
            raise AssertionError("writer-scope trigger accepted a non-KR news write")

    await expect_scope_rejection(
        "UPDATE public.news_articles SET title = 'forbidden' WHERE id = :article_id",
        {"article_id": us_article_id},
    )
    for table, extra_columns, extra_values in (
        (
            "public.symbol_news_relevance",
            ", feed_source, first_seen_at, hints, created_at, updated_at",
            ", 'hk9626_ci', now(), '{}'::jsonb, now(), now()",
        ),
        (
            "public.news_article_related_symbols",
            ", source, created_at",
            ", 'hk9626_ci', now()",
        ),
    ):
        statement = f"""
            INSERT INTO {table} (article_id, market, symbol{extra_columns})
            VALUES (:article_id, 'us', :symbol{extra_values})
        """
        await expect_scope_rejection(
            statement, {"article_id": kr_article_id, "symbol": symbol}
        )
        statement = f"""
            INSERT INTO {table} (article_id, market, symbol{extra_columns})
            VALUES (:article_id, 'kr', :symbol{extra_values})
        """
        await expect_scope_rejection(
            statement, {"article_id": us_article_id, "symbol": symbol}
        )

    async with engine.connect() as conn:
        stored_status = await conn.scalar(
            text("""
                SELECT status FROM public.symbol_news_relevance
                WHERE article_id = :article_id AND market = 'kr' AND symbol = :symbol
            """),
            {"article_id": kr_article_id, "symbol": symbol},
        )
        assert stored_status == "pending", stored_status
    print(
        "Verified KR news inserts/retries and rejected cross-market writes as Fillwire"
    )


async def exercise_investor_flow_writer(engine) -> None:
    migrate("upgrade", MARKET_WRITER_REVISION)
    payload = InvestorFlowSnapshotUpsert(
        market="kr",
        symbol="HK9645",
        snapshot_date=date(2026, 12, 21),
        foreign_net=100,
        source="manual",
    )
    lookup = text("""
        SELECT id, foreign_net
        FROM public.investor_flow_snapshots
        WHERE market = :market AND symbol = :symbol
          AND snapshot_date = :snapshot_date AND source = :source
    """)
    key = payload.model_dump(include={"market", "symbol", "snapshot_date", "source"})

    async with AsyncSession(engine) as session, session.begin():
        await session.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
        repo = InvestorFlowSnapshotsRepository(session)
        await repo.upsert(payload)
        inserted_id, inserted_net = (await session.execute(lookup, key)).one()
        assert inserted_net == 100
        await repo.upsert(payload.model_copy(update={"foreign_net": 200}))
        updated_id, updated_net = (await session.execute(lookup, key)).one()
        assert updated_id == inserted_id
        assert updated_net == 200

    print("Verified investor-flow INSERT and conflict UPDATE as Fillwire")


async def exercise_market_event_updates(engine) -> None:
    guard_query = text("""
        SELECT t.oid, t.tgenabled, p.prosrc FROM pg_catalog.pg_trigger t
        JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgrelid=pg_catalog.to_regclass('public.market_events')
        AND t.tgname='trg_market_events_writer_notice_source_guard'
        AND t.tgenabled IN ('O','A') AND (t.tgtype & 19)=19
    """)
    event_ids = {}
    async with engine.begin() as conn:
        baseline = (await conn.execute(guard_query)).one()
        for source in (
            "dart",
            "finnhub",
            "upbit_notice",
            "bithumb_notice",
            "manual",
            "kis_ksd",
            "benzinga",
        ):
            event_ids[source] = await conn.scalar(
                text("""
                    INSERT INTO public.market_events
                        (source, category, market, event_date, source_event_id, title)
                    VALUES (:source, 'earnings', 'us', CURRENT_DATE, :key, 'original')
                    RETURNING id
                """),
                {"source": source, "key": uuid4().hex},
            )
            await conn.execute(
                text("""
                    INSERT INTO public.market_event_values (event_id, metric_name)
                    VALUES (:event_id, 'guard_fixture')
                """),
                {"event_id": event_ids[source]},
            )
        await conn.execute(
            text(
                "GRANT SELECT (id), UPDATE (title) ON public.market_events TO hk9626_ci_app"
            )
        )

    async def write(
        source: str,
        statement: str,
        *,
        sqlstate: str | None = None,
        error: str = "",
        role: str = "fillwire_marketdata_login",
    ) -> None:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f"SET LOCAL ROLE {role}"))
                result = await conn.execute(
                    text(statement),
                    {"id": event_ids[source]},
                )
                assert result.rowcount == 1
        except DBAPIError as exc:
            if sqlstate is None:
                raise
            assert getattr(exc.orig, "sqlstate", None) == sqlstate, str(exc)
            assert error in str(exc), str(exc)
        else:
            assert sqlstate is None, (source, statement, sqlstate)

    async def update(
        source: str,
        changes: str,
        *,
        sqlstate: str | None = None,
        error: str = "",
        role: str = "fillwire_marketdata_login",
    ) -> None:
        await write(
            source,
            f"UPDATE public.market_events SET {changes} WHERE id = :id",
            sqlstate=sqlstate,
            error=error,
            role=role,
        )

    delete_values = "DELETE FROM public.market_event_values WHERE event_id = :id"

    migrate("upgrade", EVENT_UPDATE_REVISION)
    async with engine.connect() as conn:
        widened = (await conn.execute(guard_query)).one()
    assert widened[:2] == baseline[:2]
    assert (
        "OLD.source NOT IN ('upbit_notice', 'bithumb_notice', 'dart', 'finnhub')"
        in widened.prosrc
    )

    await update(
        "dart",
        "company_name = 'DART issuer', published_date = CURRENT_DATE, published_precision = 'date'",
    )
    await update("finnhub", "company_name = 'Finnhub issuer'")
    await update(
        "dart",
        "fetched_at = now()",
        sqlstate="P0001",
        error="outside the source allowlist",
    )
    await update(
        "finnhub",
        "published_date = CURRENT_DATE, published_precision = 'date'",
        sqlstate="P0001",
        error="outside the source allowlist",
    )
    await update("dart", "first_received_at = now()", sqlstate="42501")
    await update(
        "manual", "title = 'blocked'", sqlstate="P0001", error="may update only"
    )
    await update("manual", "title = 'app edit'", role="hk9626_ci_app")
    for source in ("upbit_notice", "bithumb_notice"):
        await update(source, "title = 'revised', fetched_at = now()")
        await update(
            source,
            "company_name = 'blocked'",
            sqlstate="P0001",
            error="outside the source allowlist",
        )

    await update(
        "kis_ksd", "title = 'blocked'", sqlstate="P0001", error="may update only"
    )
    await write("kis_ksd", delete_values, sqlstate="42501")
    migrate("upgrade", KSD_UPDATE_REVISION)
    async with engine.connect() as conn:
        ksd_guard = (await conn.execute(guard_query)).one()
    assert ksd_guard[:2] == baseline[:2]
    assert (
        "OLD.source NOT IN ('upbit_notice', 'bithumb_notice', 'dart', 'finnhub', 'kis_ksd')"
        in ksd_guard.prosrc
    )
    await update("kis_ksd", "currency = 'KRW', title = 'KSD event', fetched_at = now()")
    await update(
        "kis_ksd",
        "published_date = CURRENT_DATE",
        sqlstate="P0001",
        error="outside the source allowlist",
    )
    await update("kis_ksd", "first_received_at = now()", sqlstate="42501")
    await write("kis_ksd", delete_values)
    for source in ("dart", "finnhub", "upbit_notice", "bithumb_notice"):
        await update(source, "title = 'retained'")
        await update(
            source,
            "currency = 'USD'",
            sqlstate="P0001",
            error="outside the source allowlist",
        )
        await write(
            source,
            delete_values,
            sqlstate="P0001",
            error="may delete only KIS KSD event values",
        )
    async with engine.begin() as conn:
        result = await conn.execute(text(delete_values), {"id": event_ids["manual"]})
        assert result.rowcount == 1

    # hk 9670: Benzinga stays refused until its own revision.
    await update(
        "benzinga", "title = 'blocked'", sqlstate="P0001", error="may update only"
    )
    await update("benzinga", "symbols = ARRAY['AAPL']", sqlstate="42501")
    await write(
        "benzinga",
        delete_values,
        sqlstate="P0001",
        error="may delete only KIS KSD event values",
    )
    migrate("upgrade", BENZINGA_UPDATE_REVISION)
    async with engine.connect() as conn:
        benzinga_guard = (await conn.execute(guard_query)).one()
    assert benzinga_guard[:2] == baseline[:2]
    assert "'kis_ksd', 'benzinga')" in benzinga_guard.prosrc
    await update(
        "benzinga",
        """country = 'US', event_date = CURRENT_DATE + 1, symbol = 'AAPL',
           symbols = ARRAY['AAPL'], company_name = 'Apple', title = 'revised',
           currency = 'USD', source_url = 'https://ci.invalid/bz',
           status = 'released', source_timezone = 'UTC', time_hint = 'after_close',
           importance = 3, fiscal_year = 2026, fiscal_quarter = 4,
           provider_created_at = now(), provider_created_raw = 'created',
           provider_updated_at = now(), provider_updated_raw = 'updated',
           fetched_at = now(), raw_payload_json = '{"id": 1}',
           release_time_utc = now(), release_time_local = LOCALTIMESTAMP,
           published_at = now(), published_date = NULL,
           published_precision = 'second', published_offset = '+00:00',
           updated_at = now()""",
    )
    # group_key and category are granted for DART, so only the guard stops them.
    for change in ("group_key = 'blocked'", "category = 'dividend'"):
        await update(
            "benzinga",
            change,
            sqlstate="P0001",
            error="outside the source allowlist",
        )
    await update("benzinga", "first_received_at = now()", sqlstate="42501")
    await write("benzinga", delete_values)
    await update("kis_ksd", "currency = 'USD', title = 'KSD retained'")
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                INSERT INTO public.market_event_values (event_id, metric_name)
                VALUES (:event_id, 'guard_fixture')
            """),
            {"event_id": event_ids["kis_ksd"]},
        )
    await write("kis_ksd", delete_values)
    for source in ("dart", "finnhub", "upbit_notice", "bithumb_notice"):
        await update(source, "title = 'retained with benzinga'")
        await update(
            source,
            "symbols = ARRAY['AAPL']",
            sqlstate="P0001",
            error="outside the source allowlist",
        )
        await write(
            source,
            delete_values,
            sqlstate="P0001",
            error="may delete only KIS KSD or Benzinga event values",
        )
    await update(
        "manual", "title = 'blocked'", sqlstate="P0001", error="may update only"
    )

    migrate("downgrade", KSD_UPDATE_REVISION)
    async with engine.connect() as conn:
        restored_ksd = (await conn.execute(guard_query)).one()
    assert restored_ksd[:2] == ksd_guard[:2]
    assert restored_ksd.prosrc.split() == ksd_guard.prosrc.split()
    await update("benzinga", "fiscal_year = 2027", sqlstate="42501")
    await update(
        "benzinga", "title = 'blocked again'", sqlstate="P0001", error="may update only"
    )
    await write(
        "dart",
        delete_values,
        sqlstate="P0001",
        error="may delete only KIS KSD event values",
    )

    migrate("downgrade", KSD_UPDATE_PARENT)
    async with engine.connect() as conn:
        restored_daily = (await conn.execute(guard_query)).one()
    assert restored_daily[:2] == widened[:2]
    assert restored_daily.prosrc.split() == widened.prosrc.split()
    await write("dart", delete_values, sqlstate="42501")
    await update("kis_ksd", "currency = 'USD'", sqlstate="42501")
    await update(
        "kis_ksd", "title = 'blocked again'", sqlstate="P0001", error="may update only"
    )

    migrate("downgrade", MARKET_WRITER_REVISION)
    async with engine.connect() as conn:
        restored = (await conn.execute(guard_query)).one()
    assert restored[:2] == baseline[:2]
    assert restored.prosrc.split() == baseline.prosrc.split()
    await update("dart", "company_name = 'blocked'", sqlstate="42501")
    await update(
        "dart", "title = 'blocked'", sqlstate="P0001", error="only crypto notice rows"
    )
    await update("upbit_notice", "title = 'downgraded', fetched_at = now()")
    migrate("upgrade", EVENT_UPDATE_REVISION)
    await update("dart", "company_name = 're-upgraded'")
    print(
        "Verified source-scoped market-event UPDATEs, including KIS KSD and Benzinga, and ACL/guard downgrade"
    )


async def exercise_toss_master_writer(engine) -> None:
    suffix = uuid4().hex[:6].upper()
    kr_symbol = f"K{suffix[:5]}"
    us_symbol = f"U{suffix}"
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO public.kr_symbol_universe "
                "(symbol, name, exchange, nxt_eligible, is_active) "
                "VALUES (:symbol, 'CI KR', 'KOSPI', false, true)"
            ),
            {"symbol": kr_symbol},
        )
        await conn.execute(
            text(
                "INSERT INTO public.us_symbol_universe "
                "(symbol, exchange, name_kr, name_en, is_active) "
                "VALUES (:symbol, 'NASD', '', '', true)"
            ),
            {"symbol": us_symbol},
        )
        ids = {}
        for source, day in (
            ("toss_openapi", "2026-12-01"),
            ("toss_openapi", "2026-12-02"),
            ("naver_finance", "2026-12-01"),
        ):
            ids[(source, day)] = await conn.scalar(
                text("""
                    INSERT INTO public.market_valuation_snapshots
                        (market, symbol, snapshot_date, source)
                    VALUES ('kr', :symbol, :day, :source) RETURNING id
                """),
                {"symbol": kr_symbol, "day": date.fromisoformat(day), "source": source},
            )

    async def as_writer(statement: str, params: dict, *, sqlstate=None, error=""):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
                result = await conn.execute(text(statement), params)
                assert result.rowcount == 1, (statement, result.rowcount)
        except DBAPIError as exc:
            assert sqlstate is not None, str(exc)
            assert getattr(exc.orig, "sqlstate", None) == sqlstate, str(exc)
            assert error in str(exc), str(exc)
        else:
            assert sqlstate is None, (statement, sqlstate)

    kr_update = (
        "UPDATE public.kr_symbol_universe SET isin = 'KR0000000000', "
        "toss_master_updated_at = now() WHERE symbol = :s"
    )
    us_update = (
        "UPDATE public.us_symbol_universe SET is_common_stock = true, "
        "shares_outstanding = 10 WHERE symbol = :s"
    )
    upsert = """
        INSERT INTO public.market_valuation_snapshots
            (market, symbol, snapshot_date, source, market_cap, raw_payload)
        VALUES ('kr', :s, DATE '2026-12-02', 'toss_openapi', 5, '{}')
        ON CONFLICT ON CONSTRAINT uq_market_valuation_snapshots_market_symbol_date_source
        DO UPDATE SET market_cap = EXCLUDED.market_cap,
            raw_payload = EXCLUDED.raw_payload, computed_at = now(), updated_at = now()
    """
    delete = "DELETE FROM public.market_valuation_snapshots WHERE id = :id"
    toss_old = ids[("toss_openapi", "2026-12-01")]
    toss_new = ids[("toss_openapi", "2026-12-02")]
    naver = ids[("naver_finance", "2026-12-01")]

    # Before the revision the writer holds none of the Toss master privileges.
    await as_writer(kr_update, {"s": kr_symbol}, sqlstate="42501")
    await as_writer(upsert, {"s": kr_symbol}, sqlstate="42501")
    await as_writer(delete, {"id": toss_old}, sqlstate="42501")

    migrate("upgrade", TOSS_MASTER_REVISION)
    await as_writer(kr_update, {"s": kr_symbol})
    await as_writer(us_update, {"s": us_symbol})
    # sector_id and sector_updated_at are on neither writer UPDATE list.
    await as_writer(
        "UPDATE public.kr_symbol_universe SET sector_id = NULL WHERE symbol = :s",
        {"s": kr_symbol},
        sqlstate="42501",
    )
    await as_writer(
        "UPDATE public.us_symbol_universe SET sector_updated_at = now() "
        "WHERE symbol = :s",
        {"s": us_symbol},
        sqlstate="42501",
    )
    await as_writer(upsert, {"s": kr_symbol})
    await as_writer(
        "UPDATE public.market_valuation_snapshots SET per = 1 WHERE id = :id",
        {"id": toss_new},
        sqlstate="42501",
    )
    # Insert and update stay Toss-only for the writer, including the conflict path.
    write_error = "may write only toss_openapi valuation rows"
    await as_writer(
        """
        INSERT INTO public.market_valuation_snapshots
            (market, symbol, snapshot_date, source, market_cap, raw_payload)
        VALUES ('kr', :s, DATE '2026-12-05', 'naver_finance', 5, '{}')
        """,
        {"s": kr_symbol},
        sqlstate="P0001",
        error=write_error,
    )
    await as_writer(
        upsert.replace("'toss_openapi'", "'naver_finance'").replace(
            "DATE '2026-12-02'", "DATE '2026-12-01'"
        ),
        {"s": kr_symbol},
        sqlstate="P0001",
        error=write_error,
    )
    await as_writer(
        "UPDATE public.market_valuation_snapshots SET market_cap = 1 WHERE id = :id",
        {"id": naver},
        sqlstate="P0001",
        error=write_error,
    )
    await as_writer(
        "UPDATE public.market_valuation_snapshots SET market_cap = 1 WHERE id = :id",
        {"id": toss_new},
    )
    await as_writer(delete, {"id": toss_old})
    await as_writer(
        delete,
        {"id": naver},
        sqlstate="P0001",
        error="may delete only toss_openapi valuation rows",
    )
    async with engine.begin() as conn:
        # The AT prune path (an ordinary app role outside the writer group) is
        # not guarded; the superuser is exempt, so run it as at_app.
        await conn.execute(
            text("GRANT SELECT, DELETE ON public.market_valuation_snapshots TO at_app")
        )
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL ROLE at_app"))
        result = await conn.execute(text(delete), {"id": naver})
        assert result.rowcount == 1
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "REVOKE SELECT, DELETE ON public.market_valuation_snapshots FROM at_app"
            )
        )

    migrate("downgrade", BENZINGA_UPDATE_REVISION)
    await as_writer(kr_update, {"s": kr_symbol}, sqlstate="42501")
    await as_writer(upsert, {"s": kr_symbol}, sqlstate="42501")
    await as_writer(delete, {"id": toss_new}, sqlstate="42501")
    async with engine.connect() as conn:
        guards = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_catalog.pg_trigger WHERE tgname IN ("
                "'trg_market_valuation_writer_toss_delete_guard', "
                "'trg_market_valuation_writer_toss_write_guard')"
            )
        )
    assert guards == 0
    migrate("upgrade", TOSS_MASTER_REVISION)
    print(
        "Verified Toss symbol master writer grants, DELETE source guard and downgrade"
    )


async def exercise_fnguide_writer(engine) -> None:
    symbol = "967901"
    report_hash = "a" * 64

    async def as_writer(statement: str, params: dict, *, sqlstate=None, error=""):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
                result = await conn.execute(text(statement), params)
                assert result.rowcount == 1, (statement, result.rowcount)
        except DBAPIError as exc:
            assert sqlstate is not None, str(exc)
            assert getattr(exc.orig, "sqlstate", None) == sqlstate, str(exc)
            assert error in str(exc), str(exc)
        else:
            assert sqlstate is None, (statement, sqlstate)

    insert_observation = """
        INSERT INTO public.collection_observations
            (source, dataset, page, symbol, observed_date, fetched_at, source_url,
             company_name, status, reason, row_count)
        VALUES ('fnguide', 'financial_statements', 'Finance', :symbol,
                CURRENT_DATE, now(), 'https://ci.invalid/hk9679', 'CI Corp',
                'parsed', NULL, 1)
        RETURNING id
    """
    insert_value = """
        INSERT INTO public.financial_statement_values
            (source, market, symbol, category, account_code, account_name,
             account_group, qualifier, period_end, period_scope, period_label,
             value, value_reason, unit, digit, line_level, parent_account_code,
             line_seq, revision_seq, observed_date, first_received_at)
        VALUES ('fnguide', 'kr', :symbol, 'income', '', 'CI revenue', '', '',
                DATE '2025-12-31', 'annual', '2025', 123.45, NULL, 'KRW',
                NULL, NULL, NULL, NULL, 1, CURRENT_DATE, now())
        RETURNING id
    """

    # Before the revision the writer holds none of the FnGuide privileges.
    await as_writer(insert_observation, {"symbol": symbol}, sqlstate="42501")

    migrate("upgrade", FNGUIDE_GRANTS_REVISION)
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL ROLE fillwire_marketdata_login"))
        observation_id = await conn.scalar(text(insert_observation), {"symbol": symbol})
        value_id = await conn.scalar(text(insert_value), {"symbol": symbol})
        await conn.execute(
            text("""
                INSERT INTO public.financial_statement_confirmations
                    (observation_id, value_id)
                VALUES (:observation_id, :value_id)
            """),
            {"observation_id": observation_id, "value_id": value_id},
        )
        await conn.execute(
            text("""
                INSERT INTO public.consensus_estimates
                    (source, market, symbol, metric, lookback, source_label,
                     value, value_reason, unit, digit, revision_seq,
                     observed_date, first_received_at)
                VALUES ('fnguide', 'kr', :symbol, 'target_price', 'current',
                        'FnGuide', 70000, NULL, 'KRW', NULL, 1, CURRENT_DATE,
                        now())
            """),
            {"symbol": symbol},
        )
        await conn.execute(
            text("""
                INSERT INTO public.analyst_reports
                    (source, symbol, report_hash, report_date, broker, analyst,
                     title, source_report_id, first_received_at)
                VALUES ('fnguide', :symbol, :report_hash, CURRENT_DATE,
                        'CI Securities', 'analyst', 'CI report', 'r1', now())
            """),
            {"symbol": symbol, "report_hash": report_hash},
        )

    # Columns outside the PR #171 lists stay refused for the writer.
    await as_writer(
        """
        INSERT INTO public.collection_observations
            (source, dataset, page, symbol, observed_date, fetched_at, source_url,
             status, row_count, backfilled)
        VALUES ('fnguide', 'consensus_estimates', 'Consensus', :symbol,
                CURRENT_DATE, now(), 'https://ci.invalid/hk9679b', 'parsed', 1,
                true)
        """,
        {"symbol": symbol},
        sqlstate="42501",
    )
    await as_writer(
        "SELECT id FROM public.consensus_estimates WHERE symbol = :symbol",
        {"symbol": symbol},
        sqlstate="42501",
    )
    await as_writer(
        "UPDATE public.collection_observations SET row_count = 2 WHERE id = :id",
        {"id": observation_id},
        sqlstate="42501",
    )
    await as_writer(
        "DELETE FROM public.analyst_reports WHERE symbol = :symbol",
        {"symbol": symbol},
        sqlstate="42501",
    )

    # The append-only triggers still reject UPDATE for a privileged role.
    async with engine.begin() as conn:
        try:
            await conn.execute(
                text(
                    "UPDATE public.collection_observations SET row_count = 2 "
                    "WHERE id = :id"
                ),
                {"id": observation_id},
            )
        except DBAPIError as exc:
            assert getattr(exc.orig, "sqlstate", None) == "P0001", str(exc)
            assert "is append-only" in str(exc), str(exc)
        else:
            raise AssertionError("append-only trigger accepted an UPDATE")

    migrate("downgrade", TOSS_MASTER_REVISION)
    await as_writer(insert_value, {"symbol": symbol}, sqlstate="42501")
    migrate("upgrade", FNGUIDE_GRANTS_REVISION)
    print("Verified FnGuide writer grants, column scope and append-only guards")


async def prepare_parent(engine, reader_grants_parent: str, previous: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        await conn.execute(text("CREATE ROLE at_app NOLOGIN"))

    # hk 7788 creates the NOLOGIN NOINHERIT group and skips its broad ACL
    # checks without a login. A stock CI database grants PUBLIC read access to
    # system catalogs. Seed only the minute-reader prerequisites here, before
    # running the real hk 8865 grant for public equity bars and aggregates.
    migrate("upgrade", reader_grants_parent)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE ROLE factortrail_board_login LOGIN INHERIT NOSUPERUSER "
                "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            )
        )
        await conn.execute(
            text("GRANT CONNECT ON DATABASE minute_storage TO factortrail_board_login")
        )
        await conn.execute(
            text("GRANT USAGE ON SCHEMA public TO at_factortrail_reader")
        )
        await conn.execute(
            text("GRANT SELECT ON public.crypto_candles_1m TO at_factortrail_reader")
        )
    migrate("upgrade", previous)
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            GRANT at_factortrail_reader TO factortrail_board_login
            WITH ADMIN FALSE, INHERIT TRUE, SET FALSE
        """)
        )
        await conn.execute(text("SET LOCAL ROLE factortrail_board_login"))
        for table in (*BARS, "kr_candles_1m_evidence", "us_candles_1m_evidence"):
            await conn.execute(text(f"SELECT 1 FROM public.{table} LIMIT 1"))


async def main() -> None:
    revisions = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = revisions.get_revision(REVISION)
    reader_grants = revisions.get_revision(READER_GRANTS_REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    assert reader_grants is not None and isinstance(reader_grants.down_revision, str)
    previous = revision.down_revision
    engine = create_async_engine(settings.DATABASE_URL)
    try:
        await prepare_parent(engine, reader_grants.down_revision, previous)
        baseline = await check_policies(engine, upgraded=False)
        migrate("upgrade", REVISION)
        assert await check_policies(engine, upgraded=True) == baseline
        stamp = await exercise_writers(engine)
        migrate("downgrade", previous)
        assert await check_policies(engine, upgraded=False) == baseline
        async with engine.connect() as conn:
            for table in MINUTES:
                count = await conn.scalar(
                    text(f"SELECT count(*) FROM public.{table} WHERE time >= :stamp"),
                    {"stamp": stamp},
                )
                assert count == (2 if table == "crypto_candles_1m" else 3), (
                    table,
                    count,
                )
        migrate("upgrade", REVISION)
        assert await check_policies(engine, upgraded=True) == baseline
        await exercise_news_writer(engine)
        await exercise_investor_flow_writer(engine)
        await exercise_market_event_updates(engine)
        await exercise_toss_master_writer(engine)
        await exercise_fnguide_writer(engine)
        print(
            "Verified upgrade → downgrade with data → re-upgrade and unchanged ACLs/refresh policies"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

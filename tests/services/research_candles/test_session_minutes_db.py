"""hk 6145: collector writer against a throwaway DB (CI only).

Re-running the same bars inserts 0 rows and leaves ``retrieved_at`` (first
receipt) unchanged in the public minute tables.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_candles import session_minutes_collector as sc

# Reuse the migration fixture: old kr table + new objects created in a rolled-back tx.
from tests.test_hk6145_session_minutes_migration_db import _run_step, conn  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

T1 = datetime(2026, 11, 24, 3, 0, 0, tzinfo=UTC)
T2 = T1 + timedelta(minutes=5)


def _bars(market: str, venue: str, symbol: str):
    import pandas as pd

    labels = (
        ["2026-11-24 09:00", "2026-11-24 09:01"]
        if market == "kr"
        else ["2026-11-24 09:30", "2026-11-24 09:31"]
    )
    frame = pd.DataFrame(
        {
            "datetime": pd.to_datetime(labels),
            "open": [1, 2],
            "high": [2, 3],
            "low": [1, 1],
            "close": [2, 2],
            "volume": [5, 6],
            "value": [10, 12],
        }
    )
    return sc.bars_from_frame(
        frame,
        market=market,  # type: ignore[arg-type]
        symbol=symbol,
        venue=venue,
        observed_before=datetime(2026, 12, 1, tzinfo=UTC),
    ).bars


@pytest.mark.parametrize(
    ("market", "venue", "symbol", "table"),
    [
        ("kr", "KRX", "005930", "public.kr_candles_1m"),
        ("us", "NASD", "NVDA", "public.us_candles_1m"),
    ],
)
async def test_rerun_inserts_zero_and_keeps_first_retrieved_at(
    conn,  # noqa: F811
    market: str,
    venue: str,
    symbol: str,
    table: str,
) -> None:
    await conn.run_sync(_run_step, "upgrade")
    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
    try:
        bars = _bars(market, venue, symbol)
        assert len(bars) == 2
        writer = sc.SqlMinuteWriter(session, market)  # type: ignore[arg-type]
        assert await writer.insert(bars, batch_id="b1", retrieved_at=T1) == (2, 0)
        assert await writer.insert(bars, batch_id="b2", retrieved_at=T2) == (0, 2)

        venue_column = "venue" if market == "kr" else "exchange"
        rows = (
            await conn.execute(
                text(f"""
                    SELECT retrieved_at, batch_id, source
                    FROM {table}
                    WHERE symbol = :symbol AND {venue_column} = :venue
                      AND time = ANY(:bar_times)
                    ORDER BY time
                """),
                {
                    "symbol": symbol,
                    "venue": venue,
                    "bar_times": [bar.time_utc for bar in bars],
                },
            )
        ).all()
        assert [(r.retrieved_at, r.batch_id, r.source) for r in rows] == [
            (T1, "b1", "KIS"),
            (T1, "b1", "KIS"),
        ]
    finally:
        await session.close()


class _Rollback(Exception):
    """Raised inside a savepoint to undo what the block wrote."""


_SEED_BATCHES = ["genuine-1", None, "backfill-legacy-minute-1", "promote-1"]


def _bars_n(market: str, venue: str, symbol: str, count: int):
    import pandas as pd

    start = "2026-11-24 09:00" if market == "kr" else "2026-11-24 09:30"
    frame = pd.DataFrame(
        {
            "datetime": pd.date_range(start, periods=count, freq="min"),
            "open": list(range(1, count + 1)),
            "high": list(range(2, count + 2)),
            "low": [1] * count,
            "close": list(range(2, count + 2)),
            "volume": list(range(5, count + 5)),
            "value": list(range(10, 10 + 2 * count, 2)),
        }
    )
    return sc.bars_from_frame(
        frame,
        market=market,  # type: ignore[arg-type]
        symbol=symbol,
        venue=venue,
        observed_before=datetime(2026, 12, 1, tzinfo=UTC),
    ).bars


async def _seed_four(connection, market: str, bars) -> None:
    """Store four rows whose batch_ids are genuine, NULL, backfill and promote."""
    session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint")
    writer = sc.SqlMinuteWriter(session, market)  # type: ignore[arg-type]
    for bar, batch in zip(bars, _SEED_BATCHES, strict=True):
        await writer.insert_one(bar, batch_id=batch, retrieved_at=T1)  # type: ignore[arg-type]
    await session.commit()  # keep the seed rows in the outer transaction
    await session.close()


async def _snapshot(connection, table: str, symbol: str) -> list[tuple[datetime, str]]:
    rows = await connection.execute(
        text(f"""
            SELECT time, row_to_json(t)::text
            FROM {table} AS t
            WHERE symbol = :symbol
            ORDER BY time
        """),
        {"symbol": symbol},
    )
    return [tuple(row) for row in rows.all()]


@pytest.mark.parametrize(
    ("market", "venue", "symbol", "table"),
    [
        ("kr", "KRX", "SKIP-KR", "public.kr_candles_1m"),
        ("us", "NASD", "SKIP-US", "public.us_candles_1m"),
    ],
)
@pytest.mark.parametrize(
    ("batch", "expected", "changed"),
    [
        # A genuine batch upgrades the NULL, backfill and promote rows, not the genuine one.
        ("genuine-2", (3, 1), {1, 2, 3}),
        # A backfill batch upgrades only the NULL row.
        ("backfill-2", (1, 3), {1}),
    ],
)
async def test_skip_read_leaves_exactly_the_rows_the_upsert_leaves(
    conn,  # noqa: F811
    market: str,
    venue: str,
    symbol: str,
    table: str,
    batch: str,
    expected: tuple[int, int],
    changed: set[int],
) -> None:
    await conn.run_sync(_run_step, "upgrade")
    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
    try:
        bars = _bars_n(market, venue, symbol, 4)
        await _seed_four(conn, market, bars)
        before = await _snapshot(conn, table, symbol)

        writer = sc.SqlMinuteWriter(session, market)  # type: ignore[arg-type]
        assert await writer.insert(bars, batch_id=batch, retrieved_at=T2) == expected

        after = await _snapshot(conn, table, symbol)
        assert len(after) == 4
        assert {
            i for i, (b, a) in enumerate(zip(before, after, strict=True)) if b != a
        } == changed
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("market", "venue", "symbol", "table"),
    [
        ("kr", "KRX", "MIXED-KR", "public.kr_candles_1m"),
        ("us", "NASD", "MIXED-US", "public.us_candles_1m"),
    ],
)
async def test_batch_insert_matches_a_per_bar_insert_one_loop(
    conn,  # noqa: F811
    market: str,
    venue: str,
    symbol: str,
    table: str,
) -> None:
    await conn.run_sync(_run_step, "upgrade")
    # Four stored bars (genuine, NULL, backfill, promote) plus one new minute.
    mixed = _bars_n(market, venue, symbol, 5)
    await _seed_four(conn, market, mixed[:4])

    async def outcome(path: str):
        captured: list = []
        with pytest.raises(_Rollback):
            async with conn.begin_nested():
                session = AsyncSession(
                    bind=conn, join_transaction_mode="create_savepoint"
                )
                writer = sc.SqlMinuteWriter(session, market)  # type: ignore[arg-type]
                if path == "batch":
                    result = await writer.insert(
                        mixed, batch_id="genuine-2", retrieved_at=T2
                    )
                else:
                    flags = [
                        await writer.insert_one(
                            bar, batch_id="genuine-2", retrieved_at=T2
                        )
                        for bar in mixed
                    ]
                    result = (sum(flags), len(flags) - sum(flags))
                    # insert() commits too, so the snapshot sees the same state.
                    await session.commit()
                captured.append((result, await _snapshot(conn, table, symbol)))
                await session.close()
                raise _Rollback
        return captured[0]

    batch_result, batch_rows = await outcome("batch")
    loop_result, loop_rows = await outcome("loop")
    # The genuine row is present, the three weaker rows are upgraded, and the
    # fifth minute is new.
    assert batch_result == loop_result == (4, 1)
    assert batch_rows == loop_rows


async def test_bridge_retirement_is_noop_without_research_minute_tables(conn):  # noqa: F811
    from tests.services.retro_v1.test_session_observation_db import _upgrade

    # The shared fixture removes both tables and recreates only the old KR table.
    await conn.execute(text("DROP TABLE research.kr_candles_1m"))
    catalog = text("""
        SELECT to_regclass('research.kr_candles_1m') AS kr,
               to_regclass('research.us_candles_1m') AS us,
               to_regclass('research.kr_candles_1m_retired_8723') AS retired_kr,
               to_regclass('research.us_candles_1m_retired_8723') AS retired_us,
               pg_get_functiondef(to_regprocedure('public.guard_kr_candles_1m_update()')) AS kr_guard,
               pg_get_functiondef(to_regprocedure('public.guard_us_candles_1m_update()')) AS us_guard
    """)
    before = (await conn.execute(catalog)).one()
    assert (before.kr, before.us) == (None, None)

    await conn.run_sync(_upgrade, "20261214_hk8723_retire_bridge.py")

    assert (await conn.execute(catalog)).one() == before


@pytest.mark.parametrize(
    "unknown_vs_known", [False, True], ids=["matching-values", "unknown-vs-known"]
)
async def test_cutover_copies_and_bridges_first_receipts_without_overwriting_legacy(
    conn,  # noqa: F811
    unknown_vs_known: bool,
) -> None:
    from tests.services.retro_v1.test_session_observation_db import (
        _create_table_sql,
        _upgrade,
    )

    for market, revision in (
        ("kr", "87541fdbc954_add_kr_candles_timescale.py"),
        ("us", "e7a5b7c9d1f2_add_us_candles_timescale.py"),
    ):
        table = f"public.{market}_candles_1m"
        await conn.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
        await conn.execute(text(_create_table_sql(revision, table)))
    await conn.run_sync(_run_step, "upgrade")
    await conn.run_sync(_upgrade, "20261125_hk6322_us_toss_venue.py")

    now = await conn.scalar(text("SELECT date_trunc('minute', now())"))
    legacy = now - timedelta(minutes=3)
    copied = now - timedelta(days=2)
    relayed = now - timedelta(minutes=1)
    insert = text("""
        INSERT INTO research.us_candles_1m
            (time_utc, session_date, symbol, venue, session_segment, source,
             open, high, low, close, volume, value, retrieved_at, batch_id)
        VALUES (:at, CURRENT_DATE, 'NVDA', :venue, 'US_DAY', 'TOSS',
                2, 2, 2, 2, 1, NULL, :receipt, :batch)
        ON CONFLICT DO NOTHING
    """)
    await conn.execute(
        text("""
            INSERT INTO public.us_candles_1m
                (time, symbol, exchange, open, high, low, close, volume, value)
            VALUES (:at, 'NVDA', 'NASD', 1, 1, 1, 1, 1, 1)
        """),
        {"at": legacy},
    )
    for at, venue in ((legacy, "NASD"), (copied, "TOSS_INTEGRATED")):
        await conn.execute(
            insert, {"at": at, "venue": venue, "receipt": now, "batch": "copied"}
        )

    await conn.run_sync(_upgrade, "20261211_hk8715_public_minutes.py")
    for receipt, batch in ((now, "first"), (now + timedelta(minutes=1), "replay")):
        await conn.execute(
            insert,
            {
                "at": relayed,
                "venue": "TOSS_INTEGRATED",
                "receipt": receipt,
                "batch": batch,
            },
        )
    # An older app image still attempts to replace the existing close.
    await conn.execute(
        text("""
        INSERT INTO public.us_candles_1m (time, symbol, exchange, open, high, low, close, volume, value)
        VALUES (:at, 'NVDA', 'TOSS_INTEGRATED', 9, 9, 9, 9, 9, 9)
        ON CONFLICT (time, symbol, exchange) DO UPDATE SET close = EXCLUDED.close
    """),
        {"at": relayed},
    )
    legacy_chart = await conn.scalar(
        text("""
        SELECT close FROM public.us_candles_1m WHERE exchange = 'NASD'
    """)
    )
    assert legacy_chart == 2
    # Previous-image insert at a missing key is refused as well.
    await conn.execute(
        text("""
        INSERT INTO public.us_candles_1m
            (time, symbol, exchange, open, high, low, close, volume, value)
        VALUES (date_trunc('minute', statement_timestamp()), 'FORMING', 'NASD', 9, 9, 9, 9, 9, 9)
    """),
    )
    assert (
        await conn.scalar(
            text("""
        SELECT count(*) FROM public.us_candles_1m WHERE symbol = 'FORMING'
    """)
        )
        == 0
    )
    rows = (
        (
            await conn.execute(
                text("""
            SELECT time, exchange, close, value, retrieved_at, batch_id
            FROM public.us_candles_1m_evidence ORDER BY time
        """)
            )
        )
        .tuples()
        .all()
    )
    assert rows == [
        (copied, "TOSS_INTEGRATED", 2, None, now, "copied"),
        (legacy, "NASD", 2, None, now, "copied"),
        (relayed, "TOSS_INTEGRATED", 2, None, now, "first"),
    ]

    # Public-only receipts must be visible to the previous image after rollback.
    from pathlib import Path

    await conn.execute(
        text("""
        INSERT INTO public.us_candles_1m
            (time, symbol, exchange, open, high, low, close, volume, value,
             session_date, session_segment, source, retrieved_at, batch_id)
        VALUES (:at, 'ROLLBACK', 'NASD', 7, 7, 7, 7, 1, 7,
                CURRENT_DATE, 'US_REGULAR', 'KIS', :receipt, 'public-live')
    """),
        {"at": relayed, "receipt": now},
    )
    query = text("""
        SELECT close, retrieved_at, batch_id FROM research.us_candles_1m
        WHERE symbol = 'ROLLBACK'
    """)
    assert (await conn.execute(query)).first() is None
    rollback = Path("tests/fixtures/hk8715_rollback_minutes.sql").read_text()
    # The fixture owns the transaction, so execute the script body on its raw
    # asyncpg connection with the outer BEGIN/COMMIT omitted.
    body = rollback.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0]
    raw = (await conn.get_raw_connection()).driver_connection
    # A normal Fillwire insert happens after a public first receipt for the
    # same key; synthetic research rows can predate and differ from live data.
    for market, day, venue, segment in (
        ("kr", "session_date_kst", "KRX", "KRX_REGULAR"),
        ("us", "session_date", "NASD", "US_REGULAR"),
    ):
        for symbol, research_batch, research_price, research_time, public_first in (
            ("DUPLICATE", "fillwire-live", 7, now + timedelta(seconds=1), True),
            ("EARLIER", "fillwire-live", 7, now - timedelta(seconds=1), True),
            ("TIE", "fillwire-live", 7, now, True),
            ("PROMOTED", "promote-test", 5, now - timedelta(seconds=1), False),
            (
                "BACKFILL",
                "backfill-readthrough-test",
                5,
                now - timedelta(seconds=1),
                False,
            ),
        ):
            public_insert = sc._KR_INSERT if market == "kr" else sc._US_INSERT
            research_insert = text(f"""
                INSERT INTO research.{market}_candles_1m
                    (time_utc, symbol, venue, open, high, low, close, volume,
                     value, {day}, session_segment, source, retrieved_at, batch_id)
                VALUES (:at, :symbol, :venue, :price, :price, :price, :price, 1,
                        :value, CURRENT_DATE, :segment, 'KIS', :receipt, :research_batch)
            """)
            params = {
                "at": relayed,
                "symbol": symbol,
                "venue": venue,
                "segment": segment,
                "research_batch": research_batch,
            }
            public_write = (
                public_insert,
                {
                    "time_utc": relayed,
                    "symbol": symbol,
                    "venue": venue,
                    "session_date": now.date(),
                    "session_segment": segment,
                    "source": "KIS",
                    "open": 7,
                    "high": 7,
                    "low": 7,
                    "close": 7,
                    "volume": 1,
                    "value": 7 if unknown_vs_known and symbol == "EARLIER" else None,
                    "retrieved_at": now,
                    "batch_id": "public-live",
                },
            )
            research_write = (
                research_insert,
                params
                | {
                    "receipt": research_time,
                    "price": research_price,
                    "value": 7 if unknown_vs_known and symbol == "DUPLICATE" else None,
                },
            )
            writes = (
                (public_write, research_write)
                if public_first
                else (research_write, public_write)
            )
            for statement, payload in writes:
                await conn.execute(statement, payload)

    await raw.execute(body)
    await raw.execute(body)  # Reconciliation is repeatable.
    for market in ("kr", "us"):
        for table in (
            f"research.{market}_candles_1m",
            f"public.{market}_candles_1m_evidence",
        ):
            receipts = await conn.execute(
                text(f"""
                    SELECT symbol, close, value, retrieved_at, batch_id FROM {table}
                    WHERE symbol IN ('DUPLICATE', 'EARLIER', 'PROMOTED', 'BACKFILL', 'TIE')
                    ORDER BY symbol
                """)
            )
            assert receipts.tuples().all() == [
                ("BACKFILL", 7, None, now, "public-live"),
                ("DUPLICATE", 7, None, now, "public-live"),
                ("EARLIER", 7, None, now - timedelta(seconds=1), "fillwire-live"),
                ("PROMOTED", 7, None, now, "public-live"),
                ("TIE", 7, None, now, "fillwire-live"),
            ]
        # The earlier receipt keeps its unknown value. Chart values are not rewritten.
        assert await conn.scalar(
            text(f"""
            SELECT value FROM public.{market}_candles_1m WHERE symbol = 'EARLIER'
        """)
        ) == (7 if unknown_vs_known else None)
    assert tuple((await conn.execute(query)).one()) == (7, now, "public-live")

    # The previous image can repair an elapsed minute at a missing key after rollback.
    await conn.execute(
        text("""
            INSERT INTO public.us_candles_1m
                (time, symbol, exchange, open, high, low, close, volume, value)
            VALUES (:at, 'OLD_CACHE', 'NASD', 9, 9, 9, 9, 1, 9)
        """),
        {"at": legacy},
    )
    repaired = await conn.execute(
        text("""
        SELECT close, retrieved_at, batch_id FROM public.us_candles_1m_evidence
        WHERE symbol = 'OLD_CACHE'
    """)
    )
    assert tuple(repaired.one()) == (9, None, None)

    from asyncpg import RaiseError

    for column in ("close", "value"):
        async with conn.begin_nested():
            await conn.execute(
                text(f"""
                UPDATE research.us_candles_1m SET {column} = 8 WHERE symbol = 'ROLLBACK'
            """)
            )
            with pytest.raises(RaiseError, match="application rollback blocked"):
                async with conn.begin_nested():
                    await raw.execute(body)
            await conn.execute(
                text(f"""
                UPDATE research.us_candles_1m SET {column} = 7 WHERE symbol = 'ROLLBACK'
            """)
            )


@pytest.mark.parametrize(
    ("market", "partition", "venue", "cache_first"),
    [
        ("kr", "venue", "KRX", True),
        ("kr", "venue", "KRX", False),
        ("us", "exchange", "NASD", True),
        ("us", "exchange", "NASD", False),
    ],
)
async def test_cache_and_first_live_receipt_in_both_orders(
    conn,  # noqa: F811
    market,
    partition,
    venue,
    cache_first,  # noqa: F811
):
    from app.services.candles_sync_common import SyncTableConfig, build_insert_sql

    bar = _bars(market, venue, "CACHE")[0]
    writer_sql = sc._KR_INSERT if market == "kr" else sc._US_INSERT
    cache_sql = build_insert_sql(SyncTableConfig(f"{market}_candles_1m", partition))
    live = {
        "time_utc": bar.time_utc,
        "session_date": bar.session_date,
        "symbol": bar.symbol,
        "venue": bar.venue,
        "source": "KIS",
        "session_segment": bar.session_segment,
        "open": 2,
        "high": 2,
        "low": 2,
        "close": 2,
        "volume": 2,
        "value": None,
        "retrieved_at": T2,
        "batch_id": "first-live",
    }
    cache = {
        ("session_date_kst" if market == "kr" else "session_date"): bar.session_date,
        "time": bar.time_utc,
        "symbol": bar.symbol,
        partition: bar.venue,
        "session_segment": bar.session_segment,
        "source": "KIS",
        "open": 1,
        "high": 1,
        "low": 1,
        "close": 1,
        "volume": 1,
        "value": 1,
        "retrieved_at": None,
        "batch_id": "backfill-legacy-minute-test",
    }
    inputs = [(cache_sql, cache), (writer_sql, live)]
    for statement, payload in inputs if cache_first else reversed(inputs):
        await conn.execute(statement, payload)
    await conn.execute(writer_sql, live | {"close": 3, "batch_id": "replay"})
    row = (
        await conn.execute(
            text(f"""
        SELECT close, value, batch_id, retrieved_at
        FROM public.{market}_candles_1m_evidence WHERE symbol = 'CACHE'
    """)
        )
    ).one()
    assert tuple(row) == (2, None, "first-live", T2)


async def test_rsi_reader_excludes_cache_even_if_it_has_a_clock(conn):  # noqa: F811
    from app.services.research_candles.rsi_5m import read_minutes

    day = T1.date()
    await conn.execute(
        text("""
            INSERT INTO public.kr_candles_1m
                (time, symbol, venue, open, high, low, close, volume, value,
                 session_date_kst, retrieved_at, batch_id)
            VALUES
                (:live, 'RSI-8715', 'KRX', 1, 1, 1, 1, 1, 1, :day, :clock, 'live-receipt'),
                (:cache, 'RSI-8715', 'KRX', 9, 9, 9, 9, 1, 1, :day, :clock, 'backfill-legacy-minute-test')
        """),
        {"live": T1, "cache": T1 + timedelta(minutes=1), "day": day, "clock": T2},
    )
    async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint") as db:
        # The cutoff precedes the live minute's receipt (T2): hk 8713 keeps a
        # late-received minute visible so its bucket reads as unproven.
        minutes = await read_minutes(db, day, ["RSI-8715"], T1 + timedelta(minutes=2))
    assert [minute.time_utc for minute in minutes] == [T1]
    assert [minute.retrieved_at for minute in minutes] == [T2]


async def test_newer_cache_cannot_displace_a_collected_us_mark(conn):  # noqa: F811
    from scripts.daily_loss_monitor import _BAR_SQL

    await conn.execute(
        text("""
            INSERT INTO public.us_candles_1m
                (time, symbol, exchange, open, high, low, close, volume, value,
                 session_date, retrieved_at, batch_id)
            VALUES
                (:live, 'MARK-8715', 'NASD', 1, 1, 1, 1, 1, 1, :day, :clock, 'live-receipt'),
                (:cache, 'MARK-8715', 'NASD', 9, 9, 9, 9, 1, 1, :day, :clock, 'backfill-legacy-minute-test')
        """),
        {"live": T1, "cache": T1 + timedelta(minutes=1), "day": T1.date(), "clock": T2},
    )
    mark = (
        await conn.execute(
            text(_BAR_SQL["equity_us"]),
            {"symbols": ["MARK-8715"], "until": T2, "since": T1, "observed_at": T2},
        )
    ).one()
    assert (mark.close, mark.time_utc) == (1, T1)


async def test_kr_gap_mark_uses_closing_auction_as_of_observation(conn):  # noqa: F811
    from app.services.daily_loss_monitor.accounts import ACCOUNTS
    from app.services.daily_loss_monitor.marks import marks_at
    from scripts.daily_loss_monitor import bars_until
    from tests._research_public import adrop_relation, amove_to_public
    from tests.services.retro_v1.test_session_observation_db import _upgrade

    kind = (
        await conn.execute(
            text(
                "SELECT c.relkind::text FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'research' "
                "AND c.relname = 'kr_auction_minute_revisions'"
            )
        )
    ).scalar()
    if kind not in ("r", "p"):
        await adrop_relation(conn, "research.kr_auction_minute_revisions")
        await conn.run_sync(_upgrade, "20261126_hk6757_kr_auction_revisions.py")
    await amove_to_public(conn, "kr_auction_minute_revisions", replace=True)
    auction = T1.replace(hour=6, minute=30)
    await conn.execute(
        text("""
            INSERT INTO public.kr_candles_1m
                (time, symbol, venue, open, high, low, close, volume, value,
                 session_date_kst, retrieved_at, batch_id)
            VALUES
                (:auction, 'MARK-AUCTION', 'KRX', 7, 7, 7, 7, 1, 7, :day,
                 :receipt, 'auction-live'),
                (:later, 'MARK-AUCTION', 'KRX', 9, 9, 9, 9, 1, 9, :day,
                 :later_receipt, 'later-live')
        """),
        {
            "auction": auction,
            "receipt": auction + timedelta(minutes=1, seconds=10),
            "later": auction + timedelta(minutes=2),
            "later_receipt": auction + timedelta(minutes=3, seconds=10),
            "day": auction.date(),
        },
    )
    await conn.execute(
        text("""
            INSERT INTO public.kr_auction_minute_revisions
                (time_utc, symbol, venue, open, high, low, close, volume, value, revised_at)
            VALUES (:auction, 'MARK-AUCTION', 'KRX', 8, 8, 8, 8, 1, 8, :revision)
        """),
        {"auction": auction, "revision": auction + timedelta(minutes=5)},
    )
    lookup = marks_at(
        bars_until,
        bounds_fn=lambda market, day: (auction.replace(hour=0, minute=0), auction),
    )
    async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint") as db:
        for minutes, expected in ((1, None), (4, 7), (6, 8)):
            mark = (
                await lookup(
                    db,
                    ACCOUNTS["kis_live_kr"],
                    ["MARK-AUCTION"],
                    auction + timedelta(minutes=minutes),
                )
            )["MARK-AUCTION"]
            assert (None if mark is None else mark.price) == expected
            if mark is not None:
                assert mark.basis == "segment_close"
                assert mark.observed_at == auction + timedelta(minutes=1)

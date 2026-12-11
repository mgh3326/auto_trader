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

        rows = (
            await conn.execute(
                text(
                    f"SELECT retrieved_at, batch_id, source FROM {table} ORDER BY time"
                )
            )
        ).all()
        assert [(r.retrieved_at, r.batch_id, r.source) for r in rows] == [
            (T1, "b1", "KIS"),
            (T1, "b1", "KIS"),
        ]
    finally:
        await session.close()


async def test_cutover_copies_and_bridges_first_receipts_without_overwriting_legacy(
    conn,  # noqa: F811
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
    copied = now - timedelta(minutes=2)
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
    rows = (
        (
            await conn.execute(
                text("""
            SELECT time, exchange, close, value, retrieved_at, batch_id
            FROM public.us_candles_1m ORDER BY time
        """)
            )
        )
        .tuples()
        .all()
    )
    assert rows == [
        (legacy, "NASD", 1, 1, None, None),
        (copied, "TOSS_INTEGRATED", 2, None, now, "copied"),
        (relayed, "TOSS_INTEGRATED", 2, None, now, "first"),
    ]

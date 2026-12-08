"""hk 7095: first receipt and append-only revisions of daily candles, on PostgreSQL.

CI only (run-owned test database; not run locally by host rule). Writes go
through ``DailyCandlesRepository`` and are read back from the tables and through
``retro_symbol_events``. Revision rows are append-only, so they stay behind;
every symbol here is unique to its test.
"""

from __future__ import annotations

import asyncio
import statistics
import time
import uuid
import warnings
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal, engine
from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
    OfficialReconcileResult,
)
from app.services.krx_official_daily.store import insert_official_daily
from app.services.retro_v1 import read_retro_symbol_events
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.retro_v1.support import validate

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

#: A Friday session on XKRX and XNYS, long ended when this runs.
BAR_TIME = datetime(2026, 11, 20, tzinfo=UTC)
CANDLES = {
    MarketKey.KR: ("public.kr_candles_1d", "venue", "KRX"),
    MarketKey.US: ("public.us_candles_1d", "exchange", "NASD"),
}


def _symbol(prefix: str = "Z7095") -> str:
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


def _row(symbol: str, market: MarketKey = MarketKey.KR, **kw: Any) -> DailyCandleRow:
    values: dict[str, Any] = {
        "time_utc": BAR_TIME,
        "symbol": symbol,
        "partition": CANDLES[market][2] if market in CANDLES else "upbit_krw",
        "open": 100.0,
        "high": 110.5,
        "low": 99.0,
        "close": 101.25,
        "adj_close": None,
        "volume": 1000.0,
        "value": 101250.0,
        "source": "kis",
    }
    values.update(kw)
    return DailyCandleRow(**values)


@pytest_asyncio.fixture
async def db(db_session: AsyncSession) -> AsyncIterator[AsyncSession]:
    validate_run_owned_database_url(engine.url)
    yield db_session
    await db_session.rollback()
    for table in ("public.kr_candles_1d", "public.us_candles_1d"):
        await db_session.execute(
            text(f"DELETE FROM {table} WHERE symbol LIKE 'Z7095%'")
        )
    await db_session.execute(
        text(
            "DELETE FROM public.crypto_candles_1d WHERE instrument_id IN ("
            "SELECT id FROM crypto_instruments WHERE venue_symbol LIKE 'KRW-Z7095%')"
        )
    )
    await db_session.execute(
        text("DELETE FROM crypto_instruments WHERE venue_symbol LIKE 'KRW-Z7095%'")
    )
    await db_session.commit()


async def _write(
    session: AsyncSession,
    rows: list[DailyCandleRow],
    market: MarketKey = MarketKey.KR,
    *,
    batch_id: str = "test-batch",
    **kw: Any,
) -> int:
    repo = DailyCandlesRepository(session=session, batch_id=batch_id)
    written = await repo.upsert_rows(market=market, rows=rows, **kw)
    await session.commit()
    return written


async def _stored(
    session: AsyncSession, symbol: str, market: MarketKey = MarketKey.KR
) -> Any:
    table = CANDLES[market][0]
    result = await session.execute(
        text(
            f"SELECT *, xmin::text AS row_version FROM {table} "
            "WHERE symbol = :symbol ORDER BY time"
        ),
        {"symbol": symbol},
    )
    return result.mappings().all()


async def _revisions(
    session: AsyncSession, symbol: str, market: MarketKey = MarketKey.KR
) -> list[Any]:
    table = CANDLES[market][0]
    result = await session.execute(
        text(f"SELECT * FROM {table}_revisions WHERE symbol = :symbol ORDER BY id"),
        {"symbol": symbol},
    )
    return list(result.mappings().all())


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US])
async def test_an_insert_stamps_the_receipt_and_logs_nothing(
    db: AsyncSession, market: MarketKey
) -> None:
    symbol = _symbol()
    assert await _write(db, [_row(symbol, market)], market) == 1
    (bar,) = await _stored(db, symbol, market)
    assert bar["first_received_at"] is not None
    assert bar["first_received_at"] == bar["ingested_at"]
    assert await _revisions(db, symbol, market) == []


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US])
async def test_an_identical_rewrite_writes_nothing(
    db: AsyncSession, market: MarketKey
) -> None:
    symbol = _symbol()
    await _write(db, [_row(symbol, market)], market)
    (before,) = await _stored(db, symbol, market)
    # another scale of the same number is the same value
    same = _row(symbol, market, volume=1000, value=101250)
    assert await _write(db, [same], market) == 0
    (after,) = await _stored(db, symbol, market)
    assert dict(after) == dict(before)  # not even a new row version
    assert await _revisions(db, symbol, market) == []


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US])
async def test_a_changed_rewrite_appends_the_previous_and_new_values(
    db: AsyncSession, market: MarketKey
) -> None:
    symbol = _symbol()
    await _write(db, [_row(symbol, market)], market)
    (first,) = await _stored(db, symbol, market)
    changed = _row(symbol, market, close=105.5, volume=2000.0)
    assert await _write(db, [changed], market, batch_id="second") == 1
    (bar,) = await _stored(db, symbol, market)
    (revision,) = await _revisions(db, symbol, market)
    assert (revision["prev_close"], revision["new_close"]) == (
        Decimal("101.25"),
        Decimal("105.5"),
    )
    assert (revision["prev_volume"], revision["new_volume"]) == (1000, 2000)
    assert (revision["prev_source"], revision["new_source"]) == ("kis", "kis")
    assert revision["prev_ingested_at"] == first["ingested_at"]
    assert revision["observed_at"] == bar["ingested_at"] > first["ingested_at"]
    assert (revision["batch_id"], revision["kind"]) == ("second", "change")
    assert bar["close"] == Decimal("105.5")
    assert bar["first_received_at"] == first["first_received_at"]

    # a second change chains onto the first; the receipt time never moves
    await _write(db, [_row(symbol, market, close=106.0)], market)
    (_, second) = await _revisions(db, symbol, market)
    assert second["prev_ingested_at"] == revision["observed_at"]
    assert second["prev_close"] == revision["new_close"]
    (bar,) = await _stored(db, symbol, market)
    assert bar["first_received_at"] == first["first_received_at"]


async def test_a_source_change_with_equal_numbers_is_a_change(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    await _write(db, [_row(symbol, source="toss")])
    await _write(db, [_row(symbol, source="kis")])
    (revision,) = await _revisions(db, symbol)
    assert (revision["prev_source"], revision["new_source"]) == ("toss", "kis")


async def test_a_write_the_precedence_refuses_writes_nothing(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    await _write(db, [_row(symbol, MarketKey.US)], MarketKey.US)
    (before,) = await _stored(db, symbol, MarketKey.US)
    fallback = _row(symbol, MarketKey.US, close=1.0, source="yahoo_fallback")
    assert await _write(db, [fallback], MarketKey.US) == 0
    (after,) = await _stored(db, symbol, MarketKey.US)
    assert dict(after) == dict(before)
    assert await _revisions(db, symbol, MarketKey.US) == []


async def test_a_kept_adj_close_is_neither_compared_nor_overwritten(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    seeded = _row(symbol, MarketKey.US, adj_close=88.0, source="yahoo_fallback")
    await _write(db, [seeded], MarketKey.US)
    # only adj_close differs, and this writer has none: nothing happens
    bare = replace(seeded, adj_close=None)
    assert await _write(db, [bare], MarketKey.US, update_adj_close=False) == 0
    assert await _revisions(db, symbol, MarketKey.US) == []
    await _write(db, [replace(bare, close=102.0)], MarketKey.US, update_adj_close=False)
    (bar,) = await _stored(db, symbol, MarketKey.US)
    (revision,) = await _revisions(db, symbol, MarketKey.US)
    assert bar["adj_close"] == 88
    assert (revision["prev_adj_close"], revision["new_adj_close"]) == (88, 88)


async def test_a_batch_with_one_bar_twice_applies_both_in_order(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    await _write(db, [_row(symbol, close=101.0), _row(symbol, close=102.0)])
    (bar,) = await _stored(db, symbol)
    (revision,) = await _revisions(db, symbol)
    assert bar["close"] == 102
    assert (revision["prev_close"], revision["new_close"]) == (101, 102)
    assert revision["prev_ingested_at"] == bar["first_received_at"]


async def test_a_mixed_batch_logs_only_the_changed_bar(db: AsyncSession) -> None:
    symbol = _symbol()
    days = [BAR_TIME - timedelta(days=n) for n in (2, 1, 0)]
    rows = [_row(symbol, time_utc=day) for day in days[:2]]
    await _write(db, rows)
    batch = [rows[0], replace(rows[1], close=104.0), _row(symbol, time_utc=days[2])]
    await _write(db, batch)
    assert len(await _stored(db, symbol)) == 3
    (revision,) = await _revisions(db, symbol)
    assert revision["time"] == days[1]


async def test_an_old_row_keeps_a_null_receipt_and_still_logs_changes(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    stored_at = datetime(2026, 11, 21, tzinfo=UTC)
    await db.execute(
        text(
            "INSERT INTO public.kr_candles_1d (time, symbol, venue, open, high, "
            "low, close, volume, value, source, ingested_at, first_received_at) "
            "VALUES (:t, :symbol, 'KRX', 100, 110.5, 99, 101.25, 1000, 101250, "
            "'kis', :stored, NULL)"
        ),
        {"t": BAR_TIME, "symbol": symbol, "stored": stored_at},
    )
    await db.commit()
    (old,) = await _stored(db, symbol)
    await _write(db, [_row(symbol)])  # identical: the old row is untouched
    (same,) = await _stored(db, symbol)
    assert dict(same) == dict(old)
    await _write(db, [_row(symbol, close=103.0)])
    (changed,) = await _stored(db, symbol)
    assert changed["first_received_at"] is None
    (revision,) = await _revisions(db, symbol)
    assert revision["prev_ingested_at"] == stored_at


async def test_an_insert_only_writer_gets_the_receipt_default(
    db: AsyncSession,
) -> None:
    symbol = _symbol()
    await db.execute(
        text(
            "INSERT INTO public.us_candles_1d (time, symbol, exchange, open, high, "
            "low, close, volume, value, source) VALUES (:t, :symbol, 'NASD', "
            "1, 1, 1, 1, 1, 1, 'alpaca')"
        ),
        {"t": BAR_TIME, "symbol": symbol},
    )
    await db.commit()
    (bar,) = await _stored(db, symbol, MarketKey.US)
    assert bar["first_received_at"] == bar["ingested_at"]


async def test_crypto_keeps_the_closed_rule_and_logs_a_source_change(
    db: AsyncSession,
) -> None:
    symbol = _symbol("KRW-Z7095")
    instrument_id = (
        await db.execute(
            text(
                "INSERT INTO crypto_instruments (venue, product, venue_symbol, "
                "base_asset, quote_asset, status) VALUES ('upbit', 'spot', "
                ":symbol, :base, 'KRW', 'active') RETURNING id"
            ),
            {"symbol": symbol, "base": symbol[4:]},
        )
    ).scalar_one()
    await db.commit()
    base = _row(symbol, MarketKey.CRYPTO, source="upbit")

    async def stored() -> Any:
        result = await db.execute(
            text(
                "SELECT *, xmin::text AS row_version FROM public.crypto_candles_1d "
                "WHERE instrument_id = :i"
            ),
            {"i": instrument_id},
        )
        return result.mappings().one()

    async def revisions() -> list[Any]:
        result = await db.execute(
            text(
                "SELECT * FROM public.crypto_candles_1d_revisions "
                "WHERE instrument_id = :i ORDER BY id"
            ),
            {"i": instrument_id},
        )
        return list(result.mappings().all())

    await _write(db, [base], MarketKey.CRYPTO)
    first = await stored()
    assert first["first_received_at"] == first["ingested_at"]
    # closed and same source: the original close is kept, nothing is written
    await _write(db, [replace(base, close=999.0, high=999.0)], MarketKey.CRYPTO)
    assert dict(await stored()) == dict(first)
    assert await revisions() == []
    await _write(db, [replace(base, source="upbit_v2")], MarketKey.CRYPTO)
    (revision,) = await revisions()
    assert (revision["prev_source"], revision["new_source"]) == (
        "upbit",
        "upbit_v2",
    )
    assert revision["prev_is_closed"] is True and revision["new_is_closed"] is True
    assert revision["prev_ingested_at"] == first["ingested_at"]


#: When a bar of ``BAR_TIME`` (11-20) can no longer move, per market.
SETTLED = {
    MarketKey.KR: datetime(2026, 11, 20, 11, 0, tzinfo=UTC),  # 20:00 KST
    MarketKey.US: datetime(2026, 11, 20, 21, 0, tzinfo=UTC),
    MarketKey.CRYPTO: datetime(2026, 11, 21, 0, 0, tzinfo=UTC),
}
_ALL_MARKETS = [MarketKey.KR, MarketKey.US, MarketKey.CRYPTO]


async def _stored_at(
    db: AsyncSession,
    market: MarketKey,
    written_at: datetime,
    *,
    bar_time: datetime = BAR_TIME,
) -> tuple[DailyCandleRow, Any, Any]:
    """A bar as a write at ``written_at`` left it, plus readers of it and its log.

    The returned row is the same value, requested from the provider now.
    """
    values = {
        "t": bar_time,
        "written": written_at,
        "open": 100,
        "high": Decimal("110.5"),
        "low": 99,
        "close": Decimal("101.25"),
        "volume": 1000,
        "value": 101250,
    }
    if market == MarketKey.CRYPTO:
        symbol = _symbol("KRW-Z7095")
        key = (
            await db.execute(
                text(
                    "INSERT INTO crypto_instruments (venue, product, venue_symbol, "
                    "base_asset, quote_asset, status) VALUES ('upbit', 'spot', "
                    ":symbol, :base, 'KRW', 'active') RETURNING id"
                ),
                {"symbol": symbol, "base": symbol[4:]},
            )
        ).scalar_one()
        table, where, source = "public.crypto_candles_1d", "instrument_id", "upbit"
        await db.execute(
            text(
                "INSERT INTO public.crypto_candles_1d (instrument_id, time, open, "
                "high, low, close, base_volume, quote_volume, is_closed, source, "
                "ingested_at, first_received_at) VALUES (:key, :t, :open, :high, "
                ":low, :close, :volume, :value, TRUE, 'upbit', :written, :written)"
            ),
            {**values, "key": key},
        )
    else:
        symbol = key = _symbol()
        table, venue_column, venue = CANDLES[market]
        where, source = "symbol", "kis"
        await db.execute(
            text(
                f"INSERT INTO {table} (time, symbol, {venue_column}, open, high, "
                "low, close, volume, value, source, ingested_at, first_received_at) "
                "VALUES (:t, :symbol, :venue, :open, :high, :low, :close, :volume, "
                ":value, 'kis', :written, :written)"
            ),
            {**values, "symbol": symbol, "venue": venue},
        )
    await db.commit()

    async def bar() -> Any:
        result = await db.execute(
            text(
                f"SELECT *, xmin::text AS row_version FROM {table} WHERE {where} = :k"
            ),
            {"k": key},
        )
        return result.mappings().one()

    async def log() -> list[Any]:
        result = await db.execute(
            text(f"SELECT * FROM {table}_revisions WHERE {where} = :k ORDER BY id"),
            {"k": key},
        )
        return list(result.mappings().all())

    row = _row(
        symbol,
        market,
        time_utc=bar_time,
        source=source,
        fetch_started_at=datetime.now(UTC),
    )
    return row, bar, log


@pytest.mark.parametrize("market", _ALL_MARKETS)
async def test_one_confirmation_when_an_equal_value_arrives_after_settle(
    db: AsyncSession, market: MarketKey
) -> None:
    written = SETTLED[market] - timedelta(seconds=1)
    row, bar, log = await _stored_at(db, market, written)
    before = await bar()
    assert await _write(db, [row], market, batch_id="settle") == 1
    after = await bar()
    (revision,) = await log()
    assert (revision["kind"], revision["batch_id"]) == ("confirmation", "settle")
    names = [name[5:] for name in revision.keys() if name.startswith("prev_")]
    for name in names:
        if name != "ingested_at":
            assert revision[f"new_{name}"] == revision[f"prev_{name}"], name
            assert after[name] == before[name], name
    assert revision["prev_ingested_at"] == written
    assert revision["observed_at"] == after["ingested_at"] >= SETTLED[market]
    assert after["first_received_at"] == written
    # once the stored write is past the settle time, equal writes do nothing
    assert await _write(db, [row], market) == 0
    assert dict(await bar()) == dict(after)
    assert len(await log()) == 1


@pytest.mark.parametrize("market", _ALL_MARKETS)
async def test_a_write_stored_at_the_settle_time_is_not_confirmed_again(
    db: AsyncSession, market: MarketKey
) -> None:
    row, bar, log = await _stored_at(db, market, SETTLED[market])
    before = await bar()
    assert await _write(db, [row], market) == 0
    assert dict(await bar()) == dict(before)
    assert await log() == []


@pytest.mark.parametrize("market", _ALL_MARKETS)
async def test_a_value_fetched_before_the_settle_time_never_confirms(
    db: AsyncSession, market: MarketKey
) -> None:
    """Written after settle, but requested before it (or at an unknown time)."""
    row, bar, log = await _stored_at(db, market, SETTLED[market] - timedelta(hours=1))
    before = await bar()
    for fetched in (SETTLED[market] - timedelta(seconds=1), None):
        assert await _write(db, [replace(row, fetch_started_at=fetched)], market) == 0
        assert dict(await bar()) == dict(before)
        assert await log() == []
    # a request that started exactly at the settle time confirms
    at_settle = replace(row, fetch_started_at=SETTLED[market])
    assert await _write(db, [at_settle], market) == 1
    (revision,) = await log()
    assert revision["kind"] == "confirmation"


@pytest.mark.parametrize(
    ("bar_time", "close"),
    [
        pytest.param(
            datetime(2026, 11, 27, tzinfo=UTC),
            datetime(2026, 11, 27, 18, 0, tzinfo=UTC),
            id="early_close",
        ),
        pytest.param(
            datetime(2026, 7, 15, tzinfo=UTC),
            datetime(2026, 7, 15, 20, 0, tzinfo=UTC),
            id="summer_time",
        ),
    ],
)
async def test_a_us_bar_is_confirmed_from_its_dates_close(
    db: AsyncSession, bar_time: datetime, close: datetime
) -> None:
    row, _, log = await _stored_at(
        db, MarketKey.US, close - timedelta(minutes=5), bar_time=bar_time
    )
    early = replace(row, fetch_started_at=close - timedelta(seconds=1))
    assert await _write(db, [early], MarketKey.US) == 0
    assert await log() == []
    late = replace(row, fetch_started_at=close + timedelta(minutes=5))
    assert await _write(db, [late], MarketKey.US) == 1
    (revision,) = await log()
    assert revision["kind"] == "confirmation"
    # stored exactly at the close is already settled
    row, _, log = await _stored_at(db, MarketKey.US, close, bar_time=bar_time)
    assert await _write(db, [row], MarketKey.US) == 0
    assert await log() == []


async def test_a_us_day_without_a_session_is_never_confirmed(
    db: AsyncSession,
) -> None:
    saturday = datetime(2026, 11, 21, tzinfo=UTC)
    row, _, log = await _stored_at(
        db, MarketKey.US, saturday + timedelta(hours=3), bar_time=saturday
    )
    assert await _write(db, [row], MarketKey.US) == 0
    assert await log() == []


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US])
async def test_an_equal_rewrite_before_the_settle_time_writes_nothing(
    db: AsyncSession, market: MarketKey
) -> None:
    symbol = _symbol()
    ahead = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    ahead += timedelta(days=3)
    # a future US session, so the close exists and is still ahead
    while market == MarketKey.US and ahead.weekday() >= 5:
        ahead += timedelta(days=1)
    row = _row(symbol, market, time_utc=ahead, fetch_started_at=datetime.now(UTC))
    await _write(db, [row], market)
    (before,) = await _stored(db, symbol, market)
    assert await _write(db, [row], market) == 0
    (after,) = await _stored(db, symbol, market)
    assert dict(after) == dict(before)
    assert await _revisions(db, symbol, market) == []


async def test_a_refused_crypto_change_after_settle_is_not_a_confirmation(
    db: AsyncSession,
) -> None:
    market = MarketKey.CRYPTO
    row, bar, log = await _stored_at(db, market, SETTLED[market] - timedelta(hours=9))
    before = await bar()
    # a different close from the same source: the closed rule keeps the original
    assert await _write(db, [replace(row, close=102.0)], market) == 0
    assert dict(await bar()) == dict(before)
    assert await log() == []


async def test_concurrent_equal_writes_leave_exactly_one_confirmation(
    db: AsyncSession,
) -> None:
    row, bar, log = await _stored_at(
        db, MarketKey.KR, SETTLED[MarketKey.KR] - timedelta(hours=1)
    )
    await _concurrent_write(row, row)
    (revision,) = await log()
    assert revision["kind"] == "confirmation"
    assert (await bar())["ingested_at"] == revision["observed_at"]


async def test_retro_proves_a_bar_through_its_confirmation(db: AsyncSession) -> None:
    symbol = f"Z7{uuid.uuid4().hex[:4].upper()}"
    written = datetime(2026, 11, 20, 3, 0, tzinfo=UTC)  # mid-session
    await db.execute(
        text(
            "INSERT INTO public.kr_candles_1d (time, symbol, venue, open, high, "
            "low, close, volume, value, source, ingested_at, first_received_at) "
            "VALUES (:t, :symbol, 'KRX', 100, 110.5, 99, 101.25, 1000, 101250, "
            "'kis', :written, :written)"
        ),
        {"t": BAR_TIME, "symbol": symbol, "written": written},
    )
    await db.commit()
    # the next sync reads the same value
    await _write(db, [_row(symbol, fetch_started_at=datetime.now(UTC))])
    (confirmed,) = await _stored(db, symbol)
    await _write(db, [_row(symbol, close=103.0)])  # a later revision
    await db.commit()

    async def at(cutoff: datetime) -> dict[str, Any]:
        response = await read_retro_symbol_events(
            db,
            symbol=symbol,
            market="kr",
            known_cutoff=cutoff,
            from_=BAR_TIME.date(),
            to=BAR_TIME.date(),
        )
        await db.commit()
        return response

    response = await at(confirmed["ingested_at"])
    (bar,) = [r for r in response["data"] if r["row_type"] == "bar"]
    assert Decimal(bar["close_price"]) == Decimal("101.25")
    assert datetime.fromisoformat(bar["stored_at"]) == confirmed["ingested_at"]
    early = await at(confirmed["ingested_at"] - timedelta(microseconds=1))
    assert [r for r in early["data"] if r["row_type"] == "bar"] == []
    assert early["excluded_unproven"]["bars"] == 1
    await db.execute(
        text("DELETE FROM public.kr_candles_1d WHERE symbol = :symbol"),
        {"symbol": symbol},
    )
    await db.commit()


async def _concurrent_write(first: DailyCandleRow, second: DailyCandleRow) -> None:
    """``second`` is written while ``first`` is still uncommitted."""
    async with AsyncSessionLocal() as one, AsyncSessionLocal() as two:
        await DailyCandlesRepository(session=one).upsert_rows(
            market=MarketKey.KR, rows=[first]
        )

        async def later() -> None:
            await DailyCandlesRepository(session=two).upsert_rows(
                market=MarketKey.KR, rows=[second]
            )
            await two.commit()

        task = asyncio.create_task(later())
        await asyncio.sleep(0.5)
        assert not task.done()  # it waits for the first writer
        await one.commit()
        await asyncio.wait_for(task, timeout=10)


@pytest.mark.parametrize("seeded", [False, True])
async def test_concurrent_writers_leave_an_unbroken_log(
    db: AsyncSession, seeded: bool
) -> None:
    symbol = _symbol()
    if seeded:
        await _write(db, [_row(symbol, close=101.0)])
    await _concurrent_write(_row(symbol, close=102.0), _row(symbol, close=103.0))
    (bar,) = await _stored(db, symbol)
    log = await _revisions(db, symbol)
    assert len(log) == (2 if seeded else 1)
    written = bar["first_received_at"]
    for revision in log:
        assert revision["prev_ingested_at"] == written
        assert revision["observed_at"] > written
        written = revision["observed_at"]
    assert bar["ingested_at"] == written
    assert (log[-1]["prev_close"], log[-1]["new_close"]) == (102, 103)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE public.{table} SET batch_id = 'x' WHERE symbol = :symbol",
        "DELETE FROM public.{table} WHERE symbol = :symbol",
        "TRUNCATE public.{table}",
    ],
)
@pytest.mark.parametrize("table", ["kr_candles_1d", "us_candles_1d"])
async def test_the_revision_log_is_append_only(
    db: AsyncSession, table: str, statement: str
) -> None:
    market = MarketKey.KR if table.startswith("kr") else MarketKey.US
    symbol = _symbol()
    await _write(db, [_row(symbol, market)], market)
    await _write(db, [_row(symbol, market, close=104.0)], market)
    with pytest.raises(DBAPIError, match="append-only"):
        await db.execute(
            text(statement.format(table=f"{table}_revisions")),
            {"symbol": symbol},
        )
    await db.rollback()
    assert len(await _revisions(db, symbol, market)) == 1


async def test_retro_reads_the_value_held_at_the_cutoff(db: AsyncSession) -> None:
    # retro/v1 accepts a six character KR short code
    symbol = f"Z7{uuid.uuid4().hex[:4].upper()}"
    await _write(db, [_row(symbol, close=101.0)])
    (first,) = await _stored(db, symbol)
    await _write(db, [_row(symbol, close=102.0)])
    (second,) = await _stored(db, symbol)
    await _write(db, [_row(symbol, close=103.0)])
    await db.commit()

    async def at(cutoff: datetime) -> dict[str, Any]:
        response = await read_retro_symbol_events(
            db,
            symbol=symbol,
            market="kr",
            known_cutoff=cutoff,
            from_=BAR_TIME.date(),
            to=BAR_TIME.date(),
        )
        validate(response, "RetroSymbolEventsResponse")
        await db.commit()
        return response

    for cutoff, close, stored_at in (
        (first["ingested_at"], "101", first["ingested_at"]),
        (second["ingested_at"], "102", second["ingested_at"]),
    ):
        response = await at(cutoff)
        (bar,) = [r for r in response["data"] if r["row_type"] == "bar"]
        assert Decimal(bar["close_price"]) == Decimal(close)
        assert datetime.fromisoformat(bar["stored_at"]) == stored_at
        assert response["excluded_unproven"]["bars"] == 0
    before = await at(first["first_received_at"] - timedelta(microseconds=1))
    assert [r for r in before["data"] if r["row_type"] == "bar"] == []
    assert before["excluded_after_cutoff"]["bars"] == 1
    # a rewrite that bypasses the log moves ingested_at: nothing older is proven
    await db.execute(
        text(
            "UPDATE public.kr_candles_1d SET ingested_at = clock_timestamp() "
            "WHERE symbol = :symbol"
        ),
        {"symbol": symbol},
    )
    await db.commit()
    broken = await at(second["ingested_at"])
    assert [r for r in broken["data"] if r["row_type"] == "bar"] == []
    assert broken["excluded_unproven"]["bars"] == 1
    await db.execute(
        text("DELETE FROM public.kr_candles_1d WHERE symbol = :symbol"),
        {"symbol": symbol},
    )
    await db.commit()


#: The KR upsert before hk 7095, kept to compare behaviour and cost.
_PREVIOUS_UPSERT = """
    INSERT INTO public.kr_candles_1d
        (time, symbol, venue, open, high, low, close, volume, value, source)
    VALUES (:time, :symbol, :venue, :open, :high, :low, :close, :volume, :value,
            :source)
    ON CONFLICT (time, symbol, venue) DO UPDATE
    SET open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
        close=EXCLUDED.close, volume=EXCLUDED.volume, value=EXCLUDED.value,
        source=EXCLUDED.source, ingested_at = now()
    WHERE public.kr_candles_1d.source = 'yahoo_fallback'
       OR EXCLUDED.source = 'kis'
       OR EXCLUDED.source = 'toss_fallback'
       OR EXCLUDED.source = public.kr_candles_1d.source
"""


def _previous_params(r: DailyCandleRow) -> dict[str, Any]:
    return {
        "time": r.time_utc,
        "symbol": r.symbol,
        "venue": r.partition,
        "open": r.open,
        "high": r.high,
        "low": r.low,
        "close": r.close,
        "volume": r.volume,
        "value": r.value,
        "source": r.source,
    }


_SOURCES = ("kis", "toss", "toss_fallback", "yahoo_fallback", "yahoo", "nhplug")


async def test_the_source_precedence_matches_the_previous_upsert(
    db: AsyncSession,
) -> None:
    """Every stored/incoming source pair ends in the same bar as before hk 7095."""
    pairs = [(stored, incoming) for stored in _SOURCES for incoming in _SOURCES]

    def rows(tag: str, second: bool) -> list[DailyCandleRow]:
        return [
            _row(
                f"{tag}{n:02d}",
                source=pair[1] if second else pair[0],
                close=102.0 if second else 101.0,
            )
            for n, pair in enumerate(pairs)
        ]

    async def previous(batch: list[DailyCandleRow]) -> None:
        await db.execute(text(_PREVIOUS_UPSERT), [_previous_params(r) for r in batch])
        await db.commit()

    async def current(batch: list[DailyCandleRow]) -> None:
        await _write(db, batch)

    ends: list[list[tuple[Any, ...]]] = []
    for write in (previous, current):
        tag = _symbol("Z7095M")
        await write(rows(tag, False))
        await write(rows(tag, True))
        end = []
        for n, pair in enumerate(pairs):
            (bar,) = await _stored(db, f"{tag}{n:02d}")
            end.append((pair, bar["close"], bar["source"]))
        ends.append(end)
    assert ends[0] == ends[1]
    # the matrix holds both outcomes, so the equality is not vacuous
    assert {close for _, close, _ in ends[1]} == {101, 102}


async def test_cost_against_the_previous_upsert(db: AsyncSession) -> None:
    """1,000 bars (100 symbols of 10): insert, identical rewrite, all changed.

    The numbers are reported in the pytest warnings summary. The ceiling is
    generous; it only catches a plan that stopped using the bar index.
    """
    days = [BAR_TIME - timedelta(days=n) for n in range(10)]

    def batch(tag: str, close: float) -> list[DailyCandleRow]:
        return [
            _row(f"{tag}{n:03d}", time_utc=day, close=close)
            for n in range(100)
            for day in days
        ]

    async def previous(rows: list[DailyCandleRow]) -> None:
        await db.execute(text(_PREVIOUS_UPSERT), [_previous_params(r) for r in rows])
        await db.commit()

    async def current(rows: list[DailyCandleRow]) -> None:
        await _write(db, rows)

    results: dict[str, dict[str, float]] = {}
    for label, write in (("previous", previous), ("hk7095", current)):
        timings: dict[str, list[float]] = {"insert": [], "identical": [], "changed": []}
        for attempt in range(3):
            tag = _symbol("Z7095P")
            for phase, rows in (
                ("insert", batch(tag, 101.0)),
                ("identical", batch(tag, 101.0)),
                ("changed", batch(tag, 102.0 + attempt)),
            ):
                started = time.perf_counter()
                await write(rows)
                timings[phase].append((time.perf_counter() - started) * 1000)
        results[label] = {k: statistics.median(v) for k, v in timings.items()}
    summary = "; ".join(
        f"{phase} {results['previous'][phase]:.0f} -> {results['hk7095'][phase]:.0f} ms"
        for phase in ("insert", "identical", "changed")
    )
    warnings.warn(
        f"hk7095 database cost, 1000-row batch, median of 3 (previous -> new): "
        f"{summary}",
        UserWarning,
        stacklevel=1,
    )
    for phase in ("insert", "identical", "changed"):
        assert results["hk7095"][phase] < results["previous"][phase] * 10 + 2000


async def test_a_kr_bar_is_reconciled_to_its_official_row_once(
    db: AsyncSession,
) -> None:
    """hk 8568. Official rows are insert-only, so the symbol and day are unique."""
    symbol = f"Z{uuid.uuid4().hex[:5].upper()}"
    day = date(2090, 1, 1) + timedelta(days=int(uuid.uuid4().hex[:6], 16) % 3000)
    bar_time = datetime.combine(day, time_of_day(), UTC)
    stored = _row(
        symbol,
        time_utc=bar_time,
        open=189000.0,
        high=191500.0,
        low=187900.0,
        close=190900.0,
        volume=1000.0,
        value=190900000.0,
    )
    try:
        await _write(db, [stored])
        repo = DailyCandlesRepository(session=db, batch_id="test-batch")
        assert await repo.reconcile_kr_with_official(
            start=day, end=day
        ) == OfficialReconcileResult(0, 0)

        await insert_official_daily(
            db,
            rows=[
                {
                    "symbol": symbol,
                    "session_date": day,
                    "market": "kospi",
                    "open_price": Decimal("189000"),
                    "high_price": Decimal("191000"),
                    "low_price": Decimal("187900"),
                    "close_price": Decimal("188800"),
                    "volume": Decimal("900"),
                    "full_day_zero_volume": False,
                    "source": "krx_openapi",
                }
            ],
            first_received_at=datetime.now(UTC),
        )
        assert await repo.reconcile_kr_with_official(
            start=day, end=day
        ) == OfficialReconcileResult(1, 0)
        assert await repo.reconcile_kr_with_official(
            start=day, end=day
        ) == OfficialReconcileResult(0, 0)
        await db.commit()

        (bar,) = await _stored(db, symbol)
        assert (bar["high"], bar["close"]) == (Decimal("191000"), Decimal("188800"))
        assert (bar["volume"], bar["source"]) == (Decimal("1000"), "kis")
        (revision,) = await _revisions(db, symbol)
        assert revision["kind"] == "change"
        assert revision["prev_close"] == Decimal("190900")
        assert revision["new_close"] == Decimal("188800")
        assert revision["batch_id"] == "krx-official-test-batch"
        assert revision["observed_at"] == bar["ingested_at"]
    finally:
        await db.rollback()
        await db.execute(
            text("DELETE FROM public.kr_candles_1d WHERE symbol = :symbol"),
            {"symbol": symbol},
        )
        await db.commit()

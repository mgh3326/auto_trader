"""CI-only PostgreSQL round trip for the candidate snapshot (hk 7356).

The snapshot tables are insert-only and the triggers forbid DELETE, so every test
uses a fresh far-future time base and fresh market codes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates import service
from tests.services.upbit_exec_candidates._fixtures import book_row


def _now() -> datetime:
    minutes = int(uuid4().hex[:6], 16) % 500_000
    return datetime(2095, 1, 1, tzinfo=UTC) + timedelta(minutes=minutes * 3, seconds=30)


async def _instrument(session, market: str) -> int:
    await session.execute(
        text(
            "INSERT INTO public.crypto_instruments "
            "(venue, product, venue_symbol, base_asset, quote_asset, status) "
            "VALUES ('upbit', 'spot', :m, :b, 'KRW', 'active') "
            "ON CONFLICT (venue, product, venue_symbol) DO NOTHING"
        ),
        {"m": market, "b": market[4:]},
    )
    return (
        await session.execute(
            text(
                "SELECT id FROM public.crypto_instruments WHERE venue = 'upbit' "
                "AND product = 'spot' AND venue_symbol = :m"
            ),
            {"m": market},
        )
    ).scalar_one()


async def _bar(session, instrument_id: int, at: datetime, close: str) -> None:
    await session.execute(
        text(
            "INSERT INTO public.crypto_candles_1m (instrument_id, time, open, high, "
            "low, close, base_volume, quote_volume, is_closed, source) VALUES "
            "(:i, :t, :c, :c, :c, :c, 1, 1000, true, 'hk7356_test') "
            "ON CONFLICT (instrument_id, time) DO NOTHING"
        ),
        {"i": instrument_id, "t": at, "c": Decimal(close)},
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_build_persist_and_read_back(db_session) -> None:
    now = _now()
    anchor = service.anchor_for(now)
    market = "KRW-T" + uuid4().hex[:8].upper()
    btc = await _instrument(db_session, c.BENCHMARK_MARKET)
    alt = await _instrument(db_session, market)
    for instrument, start, end in ((btc, "100", "101"), (alt, "10", "12")):
        await _bar(db_session, instrument, anchor - timedelta(hours=24), start)
        await _bar(db_session, instrument, anchor - timedelta(hours=1), start)
        await _bar(db_session, instrument, anchor, end)
    await db_session.commit()

    async def fetch(markets):
        return {
            m: (book_row(m, bid="10000", ask="10001", size="1000"), now)
            for m in markets
        }, {}

    built = await service.build_snapshot(
        db_session, limit=30, now=now, fetch_books=fetch
    )
    rows = {row.market: row for row in built.rows}
    assert market in rows
    assert rows[market].price.relative_strength_pp["24h"] == Decimal("19.0000")
    snapshot_id = await service.persist(db_session, built, origin="cli")

    stored = (
        await db_session.execute(
            text(
                "SELECT executable, reasons, relative_strength_24h_pp, payload "
                "FROM public.upbit_exec_candidate_rows "
                "WHERE snapshot_id = :s AND market = :m"
            ),
            {"s": snapshot_id, "m": market},
        )
    ).one()
    assert stored.relative_strength_24h_pp == Decimal("19.0000")
    assert stored.payload["market"] == market
    assert stored.executable == (stored.reasons == [])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_delete_and_truncate_are_refused(db_session) -> None:
    built = service.BuiltSnapshot(
        observed_at=_now(),
        anchor_at=_now(),
        rows=[],
        universe_size=0,
        benchmark_known=False,
        notice_feed={"state": "empty", "newest_received_at": None},
    )
    snapshot_id = await service.persist(db_session, built, origin="mcp")
    for statement in (
        "UPDATE public.upbit_exec_candidate_snapshots SET origin = 'cli' WHERE id = :s",
        "DELETE FROM public.upbit_exec_candidate_snapshots WHERE id = :s",
        "TRUNCATE public.upbit_exec_candidate_rows",
    ):
        with pytest.raises(DBAPIError):
            params = {"s": snapshot_id} if ":s" in statement else {}
            await db_session.execute(text(statement), params)
        await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reasons_are_closed_and_match_executable(db_session) -> None:
    built = service.BuiltSnapshot(
        observed_at=_now(),
        anchor_at=_now(),
        rows=[],
        universe_size=0,
        benchmark_known=False,
        notice_feed={"state": "empty", "newest_received_at": None},
    )
    snapshot_id = await service.persist(db_session, built, origin="mcp")
    for executable, reasons in ((True, "{spread_wide}"), (False, "{not_a_reason}")):
        with pytest.raises(IntegrityError):
            await db_session.execute(
                text(
                    "INSERT INTO public.upbit_exec_candidate_rows (snapshot_id, market, "
                    "executable, reasons, market_event_state, deposit_withdrawal, "
                    "payload) VALUES (:s, 'KRW-AAA', :e, CAST(:r AS text[]), 'none', "
                    "'none_noticed', '{}'::jsonb)"
                ),
                {"s": snapshot_id, "e": executable, "r": reasons},
            )
        await db_session.rollback()

"""hk 8655: the real readers answer the same after old US rows are thinned (CI database)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from app.core.db import AsyncSessionLocal
from app.models.invest_momentum_event_snapshot import InvestMomentumEventSnapshot
from app.services.invest_momentum_events import intraday, retention
from app.services.invest_momentum_events.models import MomentumEventUpsert
from app.services.invest_momentum_events.repository import (
    InvestMomentumEventSnapshotsRepository,
)
from app.services.kr_symbol_funnel import reader as funnel_reader
from app.services.retro_v1 import read_us_mover_causes

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

OLD_DAY = dt.date(2026, 10, 14)
RECENT_DAY = dt.date(2026, 10, 25)
KR_DAY = dt.date(2026, 10, 14)
CUTOFF = dt.date(2026, 10, 20)
DAYS = (OLD_DAY, RECENT_DAY)
SOURCES = {"alpaca_screener": "US", "kis_overseas_ranking": "NAS"}
RAW = {"row": {"payload": "x" * 200}, "trade_value_basis": "price_times_volume"}


def _us(
    day: dt.date, symbol: str, source: str, run: int, rank: int
) -> MomentumEventUpsert:
    at = dt.datetime.combine(day, dt.time(14, 0), tzinfo=dt.UTC) + dt.timedelta(
        minutes=5 * run
    )
    return MomentumEventUpsert(
        snapshot_at=at,
        trading_date=day,
        source=source,
        surface=f"us:{source}:us_regular:up",
        market="us",
        trade_type="US",
        market_type=SOURCES[source],
        order_type="up",
        rank=rank,
        symbol=symbol,
        change_rate=Decimal(rank),
        trade_value=Decimal(1000 * (10 - run)),
        asset_type="common_stock",
        first_received_at=at + dt.timedelta(seconds=7 + len(source)),
        raw_payload=RAW,
    )


async def _clean(session) -> None:
    await session.execute(
        delete(InvestMomentumEventSnapshot).where(
            InvestMomentumEventSnapshot.trading_date.in_(DAYS)
        )
    )
    await session.commit()


async def _seed(session) -> None:
    repo = InvestMomentumEventSnapshotsRepository(session)
    for day in DAYS:
        for symbol in ("AAAA", "BBBB"):
            for source in SOURCES:
                for run in range(6):
                    # The lowest rank is NOT on the first run, so keeping only the
                    # first capture of a group would change ``best_rank``.
                    rank = 9 - run if run < 4 else 20 + run
                    await repo.insert_momentum(_us(day, symbol, source, run, rank))
    for run in range(4):
        await repo.insert_momentum(
            MomentumEventUpsert(
                snapshot_at=dt.datetime.combine(
                    KR_DAY, dt.time(0, 5 * run), tzinfo=dt.UTC
                ),
                trading_date=KR_DAY,
                source="naver_stock",
                surface="domestic_market_stock_default",
                market="kr",
                trade_type="KRX",
                market_type="ALL",
                order_type="up",
                rank=run + 1,
                symbol="005930",
                raw_payload={"kept": False},
            )
        )
    await session.commit()


def _comparable(captures: list[Any]) -> list[tuple]:
    return [
        (c.symbol, c.snapshot_at, c.surface, c.rank, c.change_rate, c.trade_value)
        for c in captures
    ]


async def _readings(session) -> dict[str, Any]:
    await (
        session.rollback()
    )  # the retro reader refuses a session already in a transaction
    causes = await read_us_mover_causes(
        session, date=OLD_DAY.isoformat(), as_of="2026-10-15T00:00:00Z"
    )
    return {
        "first_captures": _comparable(
            await intraday.first_captures(session, OLD_DAY, "us")
        ),
        "causes": causes["data"],
        "causes_total": causes["total"],
        "kr_first_captures": _comparable(
            await intraday.first_captures(session, KR_DAY, "kr")
        ),
        "kr_funnel": await funnel_reader.run(
            session, "first_capture", symbols=["005930"], day=KR_DAY
        ),
    }


async def test_readers_are_identical_before_and_after_retention(db_session) -> None:
    await _clean(db_session)
    await _seed(db_session)
    try:
        before = await _readings(db_session)
        assert before["first_captures"] and before["causes"] and before["kr_funnel"]
        count_before = await db_session.scalar(
            select(func.count()).where(
                InvestMomentumEventSnapshot.trading_date == OLD_DAY
            )
        )

        report = await retention.run_retention(
            AsyncSessionLocal, cutoff=CUTOFF, commit=True
        )
        assert report["rows_deleted"] > 0

        db_session.expire_all()
        after = await _readings(db_session)
        assert after == before
        count_after = await db_session.scalar(
            select(func.count()).where(
                InvestMomentumEventSnapshot.trading_date == OLD_DAY,
                InvestMomentumEventSnapshot.market == "us",
            )
        )
        assert 0 < count_after < count_before
        # Nothing at or after the cutoff and no KR row is touched.
        recent = await db_session.scalar(
            select(func.count()).where(
                InvestMomentumEventSnapshot.trading_date == RECENT_DAY
            )
        )
        assert recent == 2 * len(SOURCES) * 6
        kr = await db_session.scalar(
            select(func.count()).where(
                InvestMomentumEventSnapshot.market == "kr",
                InvestMomentumEventSnapshot.trading_date == KR_DAY,
            )
        )
        assert kr == 4

        again = await retention.run_retention(
            AsyncSessionLocal, cutoff=CUTOFF, commit=True
        )
        assert again["rows_deleted"] == 0
    finally:
        await _clean(db_session)


async def test_the_writer_stores_only_the_trade_value_provenance(db_session) -> None:
    await _clean(db_session)
    await _seed(db_session)
    try:
        kr_raws = (
            await db_session.scalars(
                select(InvestMomentumEventSnapshot.raw_payload).where(
                    InvestMomentumEventSnapshot.market == "kr",
                    InvestMomentumEventSnapshot.trading_date == KR_DAY,
                )
            )
        ).all()
        assert kr_raws and set(map(type, kr_raws)) == {type(None)}
        us_raws = (
            await db_session.scalars(
                select(InvestMomentumEventSnapshot.raw_payload).where(
                    InvestMomentumEventSnapshot.market == "us",
                    InvestMomentumEventSnapshot.trading_date == OLD_DAY,
                )
            )
        ).all()
        assert us_raws and all(
            raw == {"trade_value_basis": "price_times_volume"} for raw in us_raws
        )
    finally:
        await _clean(db_session)


async def test_the_cleanup_migration_slims_existing_rows_in_place(db_session) -> None:
    import importlib.util

    from sqlalchemy import text, update

    from scripts.export_market_data_schema import ROOT

    spec = importlib.util.spec_from_file_location(
        "hk8655", ROOT / "alembic/versions/20261210_hk8655_momentum_raw_null.py"
    )
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    await _clean(db_session)
    await _seed(db_session)
    try:
        model = InvestMomentumEventSnapshot
        ids = (
            await db_session.scalars(
                select(model.id)
                .where(model.trading_date == OLD_DAY)
                .order_by(model.id)
                .limit(4)
            )
        ).all()
        forms = [
            {"row": {"a": 1}, "trade_value_basis": "provider"},
            {"row": {"a": 1}},
            {"trade_value_basis": "price_times_volume"},
            {"row": 1, "trade_value_basis": ""},
        ]
        for row_id, raw in zip(ids, forms, strict=True):
            await db_session.execute(
                update(model).where(model.id == row_id).values(raw_payload=raw)
            )
        before_updated = (
            await db_session.execute(
                select(model.id, model.updated_at).where(model.id.in_(ids))
            )
        ).all()
        await db_session.commit()

        result = await db_session.execute(
            text(migration._UPDATE), {"lo": min(ids) - 1, "hi": max(ids)}
        )
        # Row 3 already holds only the provenance key and is not rewritten.
        assert result.rowcount == 3
        await db_session.commit()
        db_session.expire_all()
        stored = dict(
            (
                await db_session.execute(
                    select(model.id, model.raw_payload).where(model.id.in_(ids))
                )
            ).all()
        )
        assert [stored[i] for i in ids] == [
            {"trade_value_basis": "provider"},
            None,
            {"trade_value_basis": "price_times_volume"},
            None,
        ]
        after_updated = (
            await db_session.execute(
                select(model.id, model.updated_at).where(model.id.in_(ids))
            )
        ).all()
        assert sorted(after_updated) == sorted(before_updated)
        again = await db_session.execute(
            text(migration._UPDATE), {"lo": min(ids) - 1, "hi": max(ids)}
        )
        assert again.rowcount == 0
    finally:
        await _clean(db_session)

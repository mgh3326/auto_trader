from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.services.invest_kr_fundamentals_snapshots.repository import (
    InvestKrFundamentalsSnapshotsRepository,
    KrFundamentalsSnapshotUpsert,
)

# Synthetic KR-shaped codes distinct from any production-shaped symbols so the
# full-suite cleanup fixtures don't collide with these rows.
_SYM_A = "990001"
_SYM_B = "990002"
_SYM_OLD = "990003"


async def _cleanup(db_session) -> None:
    await db_session.execute(
        text(
            "DELETE FROM invest_kr_fundamentals_snapshots WHERE symbol IN (:a, :b, :c)"
        ),
        {"a": _SYM_A, "b": _SYM_B, "c": _SYM_OLD},
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_upsert_inserts_then_updates_idempotently(db_session):
    await _cleanup(db_session)
    repo = InvestKrFundamentalsSnapshotsRepository(db_session)
    snapshot_date = dt.date(2026, 6, 4)

    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_A,
            snapshot_date=snapshot_date,
            name="테스트종목",
            price=Decimal("10000"),
            roe_ttm=Decimal("12.5"),
            per=Decimal("8.1"),
            dividend_yield=Decimal("3.2"),
            sector="Finance",
            industry="Banks",
        )
    )
    await db_session.commit()

    first = (
        await db_session.execute(
            text(
                "SELECT computed_at FROM invest_kr_fundamentals_snapshots "
                "WHERE symbol = :s AND snapshot_date = :d"
            ),
            {"s": _SYM_A, "d": snapshot_date},
        )
    ).scalar_one()

    # Re-upsert with a changed metric on the same (symbol, snapshot_date).
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_A,
            snapshot_date=snapshot_date,
            name="테스트종목",
            price=Decimal("11000"),
            roe_ttm=Decimal("13.5"),
        )
    )
    await db_session.commit()

    rows = (
        await db_session.execute(
            text(
                "SELECT price, roe_ttm, computed_at "
                "FROM invest_kr_fundamentals_snapshots "
                "WHERE symbol = :s AND snapshot_date = :d"
            ),
            {"s": _SYM_A, "d": snapshot_date},
        )
    ).all()
    assert len(rows) == 1, "upsert must be idempotent on (symbol, snapshot_date)"
    assert rows[0].price == Decimal("11000")
    assert rows[0].roe_ttm == Decimal("13.5")
    assert rows[0].computed_at >= first


@pytest.mark.asyncio
async def test_latest_partition_returns_max_date(db_session):
    await _cleanup(db_session)
    repo = InvestKrFundamentalsSnapshotsRepository(db_session)
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_OLD,
            snapshot_date=dt.date(2026, 6, 1),
            price=Decimal("100"),
        )
    )
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_A,
            snapshot_date=dt.date(2026, 6, 4),
            price=Decimal("100"),
        )
    )
    await db_session.commit()

    latest = await repo.latest_partition()
    assert latest is not None
    assert latest >= dt.date(2026, 6, 4)


@pytest.mark.asyncio
async def test_coverage_counts_latest_and_stale(db_session):
    await _cleanup(db_session)
    repo = InvestKrFundamentalsSnapshotsRepository(db_session)
    # coverage() is table-wide. Keep this partition ahead of other committed
    # fixture rows that may exist in a parallel xdist worker, but leave these
    # rows uncommitted so this test does not leak its own latest partition.
    today = dt.date(2099, 1, 1)
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_A,
            snapshot_date=today,
            price=Decimal("100"),
        )
    )
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_B,
            snapshot_date=today,
            price=Decimal("100"),
        )
    )
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(
            symbol=_SYM_OLD,
            snapshot_date=dt.date(2098, 12, 31),
            price=Decimal("100"),
        )
    )

    coverage = await repo.coverage(today=today)
    assert coverage.latest_partition_date is not None
    assert coverage.latest_partition_date >= today
    # The two today rows are in the latest partition.
    assert coverage.latest_partition_count >= 2
    # The 2098-12-31 row is strictly before today → stale.
    assert coverage.stale_count >= 1
    assert coverage.last_computed_at is not None


@pytest.mark.asyncio
async def test_upsert_sets_post_provider_clock_on_insert_and_conflict():
    from sqlalchemy.dialects import postgresql

    class Session:
        async def execute(self, stmt):
            self.compiled = stmt.compile(dialect=postgresql.dialect())

    session = Session()
    repo = InvestKrFundamentalsSnapshotsRepository(session)
    await repo.upsert(
        KrFundamentalsSnapshotUpsert(symbol=_SYM_A, snapshot_date=dt.date(2026, 6, 4))
    )
    insert, update = str(session.compiled).split("DO UPDATE SET")
    assert "clock_timestamp()" in insert
    assert "computed_at = clock_timestamp()" in update
    assert (
        session.compiled.params["raw_payload"]["pit_computed_at_basis"]
        == "post_provider_write_clock_v1"
    )
    assert "raw_payload = excluded.raw_payload" in update


def test_provider_read_requires_write_clock_marker_before_latest_selection():
    from app.services.kr_screener.inputs import _PROVIDER_FUNDAMENTALS

    query = str(_PROVIDER_FUNDAMENTALS)
    assert (
        "raw_payload ->> 'pit_computed_at_basis' = 'post_provider_write_clock_v1'"
        in query.split("ORDER BY", 1)[0]
    )
    assert (
        "GREATEST(created_at, computed_at, updated_at) < :cutoff"
        in query.split("ORDER BY", 1)[0]
    )


@pytest.mark.asyncio
async def test_batch_attestation_runs_only_after_the_data_commit():
    class Session:
        def __init__(self):
            self.events = []

        async def commit(self):
            self.events.append("commit")

        async def execute(self, statement, params=None):
            self.events.append((str(statement), params))
            return self

        def scalar_one(self):
            return dt.datetime(2026, 12, 9, tzinfo=dt.UTC)

    session = Session()
    repo = InvestKrFundamentalsSnapshotsRepository(session)
    day = dt.date(2026, 12, 8)
    await repo.upsert(KrFundamentalsSnapshotUpsert(symbol=_SYM_A, snapshot_date=day))
    await repo.commit_and_publish(day)
    [insert, first_commit, clock, update, second_commit] = session.events
    assert "INSERT INTO" in insert[0]
    assert first_commit == second_commit == "commit"
    assert "clock_timestamp()" in clock[0]
    assert "raw_payload ->> 'pit_batch_token' = :batch_token" in update[0]
    assert update[1]["snapshot_date"] == day


@pytest.mark.integration
@pytest.mark.asyncio
async def test_provider_cutoff_between_batch_write_and_commit(db_session):
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.kr_screener.inputs import _PROVIDER_FUNDAMENTALS

    day = dt.date(2026, 12, 8)
    symbol = "990004"
    repo = InvestKrFundamentalsSnapshotsRepository(db_session)
    async with AsyncSession(bind=db_session.bind) as reader:

        async def clock():
            return (await reader.execute(text("SELECT clock_timestamp()"))).scalar_one()

        async def visible_at(cutoff):
            result = await reader.execute(
                _PROVIDER_FUNDAMENTALS,
                {"day": day, "symbols": [symbol], "cutoff": cutoff},
            )
            return result.mappings().one_or_none()

        async def write(roe):
            await repo.upsert(
                KrFundamentalsSnapshotUpsert(
                    symbol=symbol, snapshot_date=day, roe_ttm=Decimal(roe)
                )
            )

        await write(16)
        before_publish = await clock()
        assert await visible_at(before_publish) is None
        await repo.commit_and_publish(day)
        assert await visible_at(before_publish) is None
        assert (await visible_at(await clock()))["roe_ttm"] == 16

        await write(35)
        before_update = await clock()
        assert (await visible_at(before_update))["roe_ttm"] == 16
        await repo.commit_and_publish(day)
        assert await visible_at(before_update) is None
        assert (await visible_at(await clock()))["roe_ttm"] == 35
    await db_session.execute(
        text(
            "DELETE FROM public.invest_kr_fundamentals_snapshots WHERE symbol = :symbol"
        ),
        {"symbol": symbol},
    )
    await db_session.commit()

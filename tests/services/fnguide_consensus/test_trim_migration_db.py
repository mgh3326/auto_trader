"""hk 8654: the cleanup migration against the CI database."""

from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.models.fnguide import FnguideReport, FnguideSnapshot, FnguideValue

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261210_hk8654_fnguide_trim.py"
)
SYMBOLS = ("724911", "724912")
DAY1 = date(2026, 12, 1)


def _migration():
    spec = importlib.util.spec_from_file_location("hk8654_fnguide_trim_db", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _clean(session) -> None:
    ids = select(FnguideSnapshot.id).where(FnguideSnapshot.symbol.in_(SYMBOLS))
    await session.execute(
        delete(FnguideReport).where(FnguideReport.symbol.in_(SYMBOLS))
    )
    await session.execute(delete(FnguideValue).where(FnguideValue.snapshot_id.in_(ids)))
    await session.execute(
        delete(FnguideSnapshot).where(FnguideSnapshot.symbol.in_(SYMBOLS))
    )
    await session.commit()


def _snapshot(symbol, page, day, *, raw=None) -> FnguideSnapshot:
    return FnguideSnapshot(
        symbol=symbol,
        page=page,
        observed_date=day,
        fetched_at=datetime(day.year, day.month, day.day, 7, tzinfo=UTC),
        source_url="https://wcomp.fnguide.com/x",
        status="parsed",
        value_count=2,
        report_count=0,
        skipped_items=0,
        unparsed_blocks=0,
        duplicate_keys=0,
        raw_embedded=raw,
        raw_reason=None if raw is not None else "no_embedded_blocks",
    )


def _value(snapshot_id, section, item, value) -> FnguideValue:
    return FnguideValue(
        snapshot_id=snapshot_id,
        section=section,
        item_name=item,
        column_key="VAL3",
        column_label="2024/12",
        value_text=value,
    )


async def _add_finance_day(session, symbol, day, amount) -> int:
    snapshot = _snapshot(symbol, "Finance", day, raw={"charts": {}})
    session.add(snapshot)
    await session.flush()
    session.add_all(
        [
            _value(snapshot.id, "finIncome", "영업이익", amount),  # kept
            _value(snapshot.id, "finIncome", "판매비와관리비", amount),  # not read
        ]
    )
    return snapshot.id


async def test_trim_deletes_unread_cells_and_unchanged_finance_days(db_session) -> None:
    await _clean(db_session)
    migration = _migration()
    days = [DAY1 + timedelta(days=n) for n in range(5)]
    amounts = ["10", "10", "20", "20", "10"]  # runs: 10 | 20 | 10
    ids = [
        await _add_finance_day(db_session, "724911", day, amount)
        for day, amount in zip(days, amounts, strict=True)
    ]
    # Same data on another symbol must not influence the first.
    other = await _add_finance_day(db_session, "724912", days[0], "10")
    consensus = _snapshot("724911", "Consensus", DAY1, raw={"charts": {"a": 1}})
    invest = _snapshot("724911", "Invest", DAY1, raw={"charts": {"b": 2}})
    db_session.add_all([consensus, invest])
    await db_session.flush()
    db_session.add_all(
        [
            _value(consensus.id, "consensus", "목표주가", "1000"),
            _value(consensus.id, "perforTrend", "합성 지표", "5"),
            _value(invest.id, "invDividend", "DPS", "50"),
            _value(invest.id, "invStockIndex", "주가", "9"),
        ]
    )
    await db_session.commit()

    await db_session.run_sync(lambda s: migration._trim(s.connection()))
    await db_session.commit()

    remaining = (
        (
            await db_session.execute(
                select(FnguideSnapshot.id).where(
                    FnguideSnapshot.symbol == "724911",
                    FnguideSnapshot.page == "Finance",
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(remaining) == sorted([ids[0], ids[2], ids[4]])
    assert other is not None
    other_left = (
        (
            await db_session.execute(
                select(FnguideSnapshot.id).where(FnguideSnapshot.symbol == "724912")
            )
        )
        .scalars()
        .all()
    )
    assert other_left == [other]

    kept = (
        await db_session.execute(
            select(FnguideValue.section, FnguideValue.item_name).where(
                FnguideValue.snapshot_id.in_([*ids, consensus.id, invest.id])
            )
        )
    ).all()
    assert sorted(kept) == sorted(
        [("finIncome", "영업이익")] * 3
        + [("consensus", "목표주가"), ("invDividend", "DPS")]
    )

    await db_session.refresh(consensus)
    await db_session.refresh(invest)
    assert consensus.raw_embedded is None and consensus.raw_reason == "not_stored"
    # Invest (and Finance) snapshots are not updated: the reader joins on their xmin.
    assert invest.raw_embedded == {"charts": {"b": 2}}

    # A second run changes nothing.
    await db_session.run_sync(lambda s: migration._trim(s.connection()))
    again = (
        (
            await db_session.execute(
                select(FnguideSnapshot.id).where(FnguideSnapshot.symbol == "724911")
            )
        )
        .scalars()
        .all()
    )
    assert sorted(again) == sorted([ids[0], ids[2], ids[4], consensus.id, invest.id])
    await _clean(db_session)


async def test_a_rerun_removes_orphan_finance_snapshots_left_by_an_interrupted_run(
    db_session,
) -> None:
    """hk 8658: values gone, snapshot left (the old two-statement phase B)."""
    await _clean(db_session)
    migration = _migration()
    keep = await _add_finance_day(db_session, "724911", DAY1, "10")
    orphan = _snapshot("724911", "Finance", DAY1 + timedelta(days=1), raw={"c": 1})
    db_session.add(orphan)
    await db_session.commit()

    await db_session.run_sync(lambda s: migration._trim(s.connection()))
    await db_session.commit()

    left = (
        (
            await db_session.execute(
                select(FnguideSnapshot.id).where(FnguideSnapshot.symbol == "724911")
            )
        )
        .scalars()
        .all()
    )
    assert left == [keep]
    await _clean(db_session)

"""CI-only PostgreSQL contracts for the KR swing tables (hk 8231).

The tables come from the migration's own DDL, installed once per database
when they are missing. Each test uses a fresh rule_version, so earlier runs
cannot collide with it. Refusals run in their own savepoint, so the seeded row
survives each one and every trigger is exercised against a real target.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.kr_swing.rules import OutcomeRow
from app.services.kr_swing.store import (
    SignalRecord,
    claim_session,
    insert_outcomes,
    insert_signals,
    store_entry,
)
from tests._research_public import adrop_relation, amove_to_public

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261204_hk8231_kr_swing.py"
)


@pytest_asyncio.fixture
async def swing_tables(db_session):
    spec = importlib.util.spec_from_file_location("hk8231_kr_swing_db", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await db_session.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
    connection = await db_session.connection()
    ddl = {
        "kr_swing_signals": module._CREATE_SIGNALS,
        "kr_swing_outcomes": module._CREATE_OUTCOMES,
        "kr_swing_sessions": module._CREATE_SESSIONS,
        "kr_swing_entries": module._CREATE_ENTRIES,
    }
    present = [
        (
            await db_session.execute(
                text("SELECT to_regclass(:ref) IS NOT NULL"),
                {"ref": f"public.{name}"},
            )
        ).scalar_one()
        for name in ddl
    ]
    if not all(present):
        for name in ddl:
            await adrop_relation(connection, f"public.{name}")
            await adrop_relation(connection, f"research.{name}")
        for statement in ddl.values():
            await connection.exec_driver_sql(statement)
        # Guards fire on the research table; they travel with it on the move.
        for guard in module.GUARD_DDL:
            await connection.exec_driver_sql(guard)
        # hk 8716: the migration DDL still creates the tables in research. Move
        # only after every child table has bound its research.* references.
        await amove_to_public(connection, *ddl)
    await db_session.commit()
    return module


def _record(rule_version: str) -> SignalRecord:
    return SignalRecord(
        rule_version=rule_version,
        session_date=date(2090, 1, 5),
        symbol="000001",
        grp="A",
        display_only=False,
        close=Decimal("100"),
        conditions={"breakout": True},
        capture_time=datetime(2090, 1, 6, 8, 30, tzinfo=UTC),
        capture_source="krx_official_daily",
        first_enterable_at=datetime(2090, 1, 6, 0, 0, tzinfo=UTC),
        universe_basis="test",
    )


@pytest.mark.asyncio
async def test_claim_is_first_wins_and_a_rerun_inserts_zero_rows(
    db_session, swing_tables
) -> None:
    rule_version = f"kr-swing-test-{uuid4().hex}"
    counts = {"group_a": 1}
    assert (
        await claim_session(db_session, rule_version, date(2090, 1, 5), counts) is True
    )
    assert (
        await claim_session(db_session, rule_version, date(2090, 1, 5), counts) is False
    )

    assert await insert_signals(db_session, [_record(rule_version)]) == 1
    assert await insert_signals(db_session, [_record(rule_version)]) == 0

    signal_id = (
        await db_session.execute(
            text("SELECT id FROM public.kr_swing_signals WHERE rule_version = :rv"),
            {"rv": rule_version},
        )
    ).scalar_one()
    row = OutcomeRow(
        "horizon", 1, "unfilled_gap", None, None, None, None, None, None, None, None
    )
    evidence = datetime(2090, 1, 6, 8, 30, tzinfo=UTC)
    assert await insert_outcomes(db_session, signal_id, [(row, evidence)]) == 1
    assert await insert_outcomes(db_session, signal_id, [(row, evidence)]) == 0


@pytest.mark.asyncio
async def test_update_and_delete_are_refused_and_the_seed_survives(
    db_session, swing_tables
) -> None:
    rule_version = f"kr-swing-test-{uuid4().hex}"
    await insert_signals(db_session, [_record(rule_version)])
    await db_session.commit()
    for statement in (
        "UPDATE public.kr_swing_signals SET universe_basis = 'x' WHERE rule_version = :rv",
        "DELETE FROM public.kr_swing_signals WHERE rule_version = :rv",
    ):
        with pytest.raises(DBAPIError, match="insert-only") as refused:
            async with db_session.begin_nested():
                await db_session.execute(text(statement), {"rv": rule_version})
        assert refused.value.orig.sqlstate == "23001"
    remaining = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM public.kr_swing_signals WHERE rule_version = :rv"
            ),
            {"rv": rule_version},
        )
    ).scalar_one()
    assert remaining == 1


@pytest.mark.asyncio
async def test_entry_is_stored_once_and_the_first_decision_wins(
    db_session, swing_tables
) -> None:
    rule_version = f"kr-swing-test-{uuid4().hex}"
    await insert_signals(db_session, [_record(rule_version)])
    signal_id = (
        await db_session.execute(
            text("SELECT id FROM public.kr_swing_signals WHERE rule_version = :rv"),
            {"rv": rule_version},
        )
    ).scalar_one()
    evidence = datetime(2090, 1, 6, 8, 30, tzinfo=UTC)
    first = await store_entry(
        db_session,
        signal_id,
        ("filled", Decimal("101")),
        entry_session=date(2090, 1, 6),
        evidence_at=evidence,
    )
    second = await store_entry(
        db_session,
        signal_id,
        ("unfilled_gap", None),
        entry_session=date(2090, 1, 6),
        evidence_at=evidence,
    )
    assert first == ("filled", Decimal("101"))
    assert second == first

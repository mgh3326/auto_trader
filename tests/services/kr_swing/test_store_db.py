"""CI-only PostgreSQL contracts for the KR swing tables (hk 8231).

Each test uses a fresh rule_version so earlier runs cannot collide with it; the
tables are insert-only, so nothing is cleaned up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.kr_swing.rules import OutcomeRow
from app.services.kr_swing.store import SignalRecord, insert_outcomes, insert_signals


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
async def test_rerun_inserts_zero_rows(db_session) -> None:
    rule_version = f"kr-swing-test-{uuid4().hex}"
    assert await insert_signals(db_session, [_record(rule_version)]) == 1
    assert await insert_signals(db_session, [_record(rule_version)]) == 0

    signal_id = (
        await db_session.execute(
            text("SELECT id FROM research.kr_swing_signals WHERE rule_version = :rv"),
            {"rv": rule_version},
        )
    ).scalar_one()
    row = OutcomeRow(
        "horizon", 1, "unfilled_gap", None, None, None, None, None, None, None, None
    )
    assert await insert_outcomes(db_session, signal_id, [row]) == 1
    assert await insert_outcomes(db_session, signal_id, [row]) == 0


@pytest.mark.asyncio
async def test_update_and_delete_are_refused_for_the_writer(db_session) -> None:
    rule_version = f"kr-swing-test-{uuid4().hex}"
    await insert_signals(db_session, [_record(rule_version)])
    for statement in (
        "UPDATE research.kr_swing_signals SET universe_basis = 'x' WHERE rule_version = :rv",
        "DELETE FROM research.kr_swing_signals WHERE rule_version = :rv",
    ):
        with pytest.raises(DBAPIError):
            await db_session.execute(text(statement), {"rv": rule_version})
        await db_session.rollback()

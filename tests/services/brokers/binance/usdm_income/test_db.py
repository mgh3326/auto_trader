"""CI-only PostgreSQL contracts for ``review.binance_usdm_income`` (hk 7369).

The table is append-only: committed rows stay in the run-owned test database.
Each test uses random ``tran_id`` values so rows of other tests never collide
on the ``(income_type, tran_id)`` dedupe key.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.db import AsyncSessionLocal
from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry
from app.services.brokers.binance.usdm_income.store import (
    income_row_values,
    insert_income_rows,
    list_income_records,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TABLE = "review.binance_usdm_income"
RECEIVED = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _row(**overrides) -> dict:
    entry = FuturesDemoIncomeEntry(
        tran_id=f"hk7369-{secrets.token_hex(8)}",
        income_type="FUNDING_FEE",
        symbol="XRPUSDT",
        income=Decimal("-0.5"),
        asset="USDT",
        time_ms=1763686400000,
        trade_id=None,
        info="FUNDING_FEE",
    )
    values = income_row_values(
        entry, signal_key="sig-test", attribution="matched", received_at=RECEIVED
    )
    values.update(overrides)
    return values


async def test_insert_dedupe_and_read_back() -> None:
    row = _row()
    async with AsyncSessionLocal() as session:
        first = await insert_income_rows(session, [row])
        await session.commit()
        # Same (income_type, tran_id) inserts zero rows — reruns are idempotent.
        second = await insert_income_rows(session, [row])
        await session.commit()
    assert first == 1 and second == 0

    records = await list_income_records(AsyncSessionLocal)
    match = [r for r in records if r.tran_id == row["tran_id"]]
    assert len(match) == 1
    record = match[0]
    assert record.income_type == "FUNDING_FEE"
    assert record.income == Decimal("-0.5")
    assert record.signal_key == "sig-test"
    assert record.attribution == "matched"
    assert record.income_time.tzinfo is not None


async def test_triggers_reject_update_delete_and_truncate() -> None:
    row = _row()
    async with AsyncSessionLocal() as session:
        await insert_income_rows(session, [row])
        await session.commit()

    async with AsyncSessionLocal() as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                text(f"UPDATE {TABLE} SET asset = 'XXX' WHERE tran_id = :t"),
                {"t": row["tran_id"]},
            )
        with pytest.raises(DBAPIError):
            await session.execute(
                text(f"DELETE FROM {TABLE} WHERE tran_id = :t"),
                {"t": row["tran_id"]},
            )

    async with AsyncSessionLocal() as session:
        with pytest.raises(DBAPIError):
            await session.execute(text(f"TRUNCATE {TABLE}"))


async def test_check_constraints_close_the_vocabularies() -> None:
    async with AsyncSessionLocal() as session:
        with pytest.raises(IntegrityError):
            await insert_income_rows(session, [_row(income_type="AIRDROP")])
        with pytest.raises(IntegrityError):
            await insert_income_rows(session, [_row(attribution="guessed")])
        await session.rollback()

"""Row mapping and chunked insert shape for ``store.py`` (hk 7369).

No database: ``insert_income_rows`` is exercised against a fake session that
records the statements, and the compiled DML is checked for the
``ON CONFLICT DO NOTHING`` dedupe contract.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry
from app.services.brokers.binance.usdm_income.store import (
    income_row_values,
    insert_income_rows,
)
from app.services.brokers.binance.usdm_income.types import income_time_ms_to_dt

pytestmark = pytest.mark.unit

RECEIVED = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
T0_MS = 1763686400000


def _entry(**overrides) -> FuturesDemoIncomeEntry:
    values = {
        "tran_id": "t1",
        "income_type": "FUNDING_FEE",
        "symbol": "XRPUSDT",
        "income": Decimal("-0.5"),
        "asset": "USDT",
        "time_ms": T0_MS,
        "trade_id": None,
        "info": "FUNDING_FEE",
    }
    values.update(overrides)
    return FuturesDemoIncomeEntry(**values)


def test_income_row_values_maps_every_column() -> None:
    row = income_row_values(
        _entry(trade_id="42"),
        signal_key="sig-1",
        attribution="matched",
        received_at=RECEIVED,
    )
    assert row == {
        "tran_id": "t1",
        "income_type": "FUNDING_FEE",
        "symbol": "XRPUSDT",
        "income": Decimal("-0.5"),
        "asset": "USDT",
        "income_time": income_time_ms_to_dt(T0_MS),
        "trade_id": "42",
        "info": "FUNDING_FEE",
        "signal_key": "sig-1",
        "attribution": "matched",
        "first_received_at": RECEIVED,
    }
    # created_at is server_default — never sent by the writer.
    assert "created_at" not in row and "id" not in row


class _FakeResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, rowcount: int = 1) -> None:
        self.statements: list[object] = []
        self.flushed = False
        self._rowcount = rowcount

    async def execute(self, statement):  # noqa: ANN001 - test double
        self.statements.append(statement)
        return _FakeResult(self._rowcount)

    async def flush(self) -> None:
        self.flushed = True


@pytest.mark.asyncio
async def test_insert_is_chunked_and_conflict_safe() -> None:
    session = _FakeSession(rowcount=1)
    rows = [
        income_row_values(
            _entry(tran_id=f"t{i}"),
            signal_key=None,
            attribution="no_window",
            received_at=RECEIVED,
        )
        for i in range(501)
    ]
    inserted = await insert_income_rows(session, rows)
    # 501 rows -> chunks of 500 + 1; the fake reports rowcount 1 per chunk.
    assert inserted == 2
    assert len(session.statements) == 2
    assert session.flushed is True
    for statement in session.statements:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "ON CONFLICT DO NOTHING" in sql
        assert "review.binance_usdm_income" in sql or "binance_usdm_income" in sql


@pytest.mark.asyncio
async def test_insert_empty_is_a_noop() -> None:
    session = _FakeSession()
    assert await insert_income_rows(session, []) == 0
    assert session.statements == []

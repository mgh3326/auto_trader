"""Daily and minute candle writers bind exact decimals, never float (hk 7424).

A float bound to a ``numeric`` column is encoded by asyncpg as ``Decimal(float)``,
which stores 57.6 as 57.60000000000000142108547152020037174224853515625. These
tests capture the bind parameters each writer sends, with no database.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
)
from app.services.minute_candles.repository import (
    MinuteCandleRow,
    MinuteCandlesRepository,
)

_NUMERIC_KEYS = ("open", "high", "low", "close", "base_volume", "quote_volume")


class _Result:
    rowcount = 0

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return []


class _CapturingSession:
    """Records every ``(statement, params)`` the writer executes."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any]] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        self.calls.append((statement, params))
        return _Result()


def _bind_rows(session: _CapturingSession) -> list[dict[str, Any]]:
    """Every row dict sent to the database, across all statements."""
    rows: list[dict[str, Any]] = []
    for _, params in session.calls:
        if isinstance(params, list):
            rows.extend(params)
    return rows


def _assert_exact_57_6(row: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        value = row[key]
        assert isinstance(value, Decimal), f"{key} bound as {type(value).__name__}"
        assert str(value) == "57.6", f"{key} bound as {value}"


@pytest.mark.asyncio
async def test_crypto_daily_write_binds_provider_decimal_text() -> None:
    session = _CapturingSession()
    repo = DailyCandlesRepository(session=session)  # type: ignore[arg-type]
    row = DailyCandleRow(
        time_utc=dt.datetime(2026, 11, 29, tzinfo=dt.UTC),
        symbol="KRW-WLFI",
        partition="upbit_krw",
        open=57.6,
        high=57.6,
        low=57.6,
        close=57.6,
        adj_close=None,
        volume=12.5,
        value=1300.0,
        source="upbit",
    )

    await repo.upsert_crypto_rows_by_instrument_id(instrument_id=7, rows=[row])

    # The insert and the change statement both receive the batch.
    bound = _bind_rows(session)
    assert bound
    for bound_row in bound:
        _assert_exact_57_6(bound_row, ("open", "high", "low", "close"))
        assert str(bound_row["base_volume"]) == "12.5"
        assert str(bound_row["quote_volume"]) == "1300.0"


@pytest.mark.asyncio
async def test_kr_daily_write_binds_provider_decimal_text() -> None:
    session = _CapturingSession()
    repo = DailyCandlesRepository(session=session)  # type: ignore[arg-type]
    row = DailyCandleRow(
        time_utc=dt.datetime(2026, 11, 27, 15, 0, tzinfo=dt.UTC),
        symbol="005930",
        partition="KRX",
        open=57.6,
        high=57.6,
        low=57.6,
        close=57.6,
        adj_close=None,
        volume=1000.0,
        value=57600.0,
        source="kis",
    )

    await repo.upsert_rows(market=MarketKey.KR, rows=[row])

    bound = _bind_rows(session)
    assert bound, "the KR write sent no rows"
    for bound_row in bound:
        _assert_exact_57_6(bound_row, ("open", "high", "low", "close"))


@pytest.mark.asyncio
async def test_minute_write_binds_exact_decimal_for_float_and_decimal_inputs() -> None:
    session = _CapturingSession()
    repo = MinuteCandlesRepository(session=session)  # type: ignore[arg-type]
    row = MinuteCandleRow(
        instrument_id=7,
        time_utc=dt.datetime(2026, 11, 29, 1, 0, tzinfo=dt.UTC),
        open=57.6,
        high=Decimal("57.6"),
        low=57.6,
        close=Decimal("57.6"),
        base_volume=57.6,
        quote_volume=None,
        source="upbit",
    )

    await repo.insert_rows(rows=[row])

    # The chunked insert binds one flat dict keyed ``<column>_<row index>``.
    ((_, params),) = session.calls
    assert isinstance(params, dict)
    row_zero = {
        key.removesuffix("_0"): value
        for key, value in params.items()
        if key.endswith("_0")
    }
    _assert_exact_57_6(row_zero, ("open", "high", "low", "close", "base_volume"))
    assert row_zero["quote_volume"] is None
    assert set(_NUMERIC_KEYS) <= set(row_zero)

"""hk 8655: ranking snapshot rows no longer store the raw provider payload."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from app.services.invest_momentum_events.models import MomentumEventUpsert
from app.services.invest_momentum_events.repository import (
    InvestMomentumEventSnapshotsRepository,
    slim_raw_payload,
)

pytestmark = pytest.mark.unit

T1 = dt.datetime(2026, 12, 9, 14, 30, tzinfo=dt.UTC)


class _CapturingSession:
    """Records the INSERT the repository builds; never touches a database."""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)

        class _Result:
            rowcount = 1

        return _Result()


def _payload(raw: dict[str, Any] | None, **extra: Any) -> MomentumEventUpsert:
    return MomentumEventUpsert(
        snapshot_at=T1,
        trading_date=dt.date(2026, 12, 9),
        source=extra.pop("source", "alpaca_screener"),
        surface=extra.pop("surface", "us:alpaca_screener:us_regular:up"),
        market="us",
        trade_type="US",
        market_type="US",
        order_type="up",
        rank=1,
        symbol="NVDA",
        raw_payload=raw,
        **extra,
    )


def _stored_raw(session: _CapturingSession) -> Any:
    (statement,) = session.statements
    return statement.compile().params["raw_payload"]


def test_slim_keeps_only_the_trade_value_provenance() -> None:
    raw = {
        "row": {"symbol": "NVDA", "volume": 3},
        "response": {"last_updated": "2026-12-09T14:29:00Z"},
        "trade_value_basis": "price_times_volume",
    }
    assert slim_raw_payload(raw) == {"trade_value_basis": "price_times_volume"}


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"row": {"symbol": "NVDA"}},
        {"hts_avls": "10224000", "hts_avls_unit_krw": "100000000"},
        {"trade_value_basis": ""},
        {"trade_value_basis": None},
    ],
)
def test_slim_stores_null_when_nothing_is_kept(raw: dict[str, Any] | None) -> None:
    assert slim_raw_payload(raw) is None


@pytest.mark.asyncio
async def test_insert_momentum_does_not_store_the_provider_row() -> None:
    session = _CapturingSession()
    repo = InvestMomentumEventSnapshotsRepository(session)  # type: ignore[arg-type]
    big = {
        "row": {"symbol": "NVDA", "payload": "x" * 5000},
        "trade_value_basis": "provider",
    }
    assert await repo.insert_momentum(_payload(big)) is True
    assert _stored_raw(session) == {"trade_value_basis": "provider"}


@pytest.mark.asyncio
async def test_insert_momentum_stores_null_for_a_kr_row_with_a_raw_payload() -> None:
    session = _CapturingSession()
    repo = InvestMomentumEventSnapshotsRepository(session)  # type: ignore[arg-type]
    kr = _payload(
        {
            "stck_shrn_iscd": "005930",
            "hts_avls": "4200000",
            "hts_avls_unit_krw": "100000000",
        },
        source="kis_domestic_ranking",
        surface="stock:kis_domestic_ranking:NXT:nxt_pre:ALL:up",
    )
    assert await repo.insert_momentum(kr) is True
    assert _stored_raw(session) is None


@pytest.mark.asyncio
async def test_the_columns_readers_use_are_still_written() -> None:
    session = _CapturingSession()
    repo = InvestMomentumEventSnapshotsRepository(session)  # type: ignore[arg-type]
    row = _payload(
        {"row": {}},
        first_received_at=T1,
        asset_type="common_stock",
        field_reasons={"trade_value": "not_in_payload"},
    )
    await repo.insert_momentum(row)
    params = session.statements[0].compile().params
    for column in (
        "market",
        "trading_date",
        "order_type",
        "symbol",
        "rank",
        "surface",
        "source",
        "first_received_at",
        "asset_type",
        "field_reasons",
        "snapshot_at",
    ):
        assert params[column] is not None, column

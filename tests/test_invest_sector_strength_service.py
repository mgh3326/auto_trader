from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.routers.dependencies import get_authenticated_user
from app.routers.invest_api import router as invest_router
from app.schemas.invest_sector_strength import SectorStrengthResponse
from app.services.invest_sector_strength import (
    _MARKET_SQL,
    _begin_read_only,
    _build_market,
)


def _synthetic_rows(*, sessions: int = 280):
    weekdays = []
    current = date(2025, 1, 1)
    while len(weekdays) < sessions:
        if current.weekday() < 5:
            weekdays.append(current)
        current += timedelta(days=1)
    rows = []
    for sector_index, sector in enumerate(("tech", "health", "finance", "energy")):
        for member_index in range(5):
            symbol = f"{sector_index}{member_index:05d}"
            for index, session in enumerate(weekdays):
                close = 100 * (1 + (0.0015 - sector_index * 0.0004)) ** index
                close *= 1 + member_index * 0.00001
                rows.append(
                    {
                        "symbol": symbol,
                        "symbol_name": f"{sector} {member_index}",
                        "sector_key": sector,
                        "sector_name": sector.title(),
                        "session_date": session,
                        "close_price": close,
                        "return_price": close,
                    }
                )
    return rows


def test_sector_strength_computes_returns_breadth_leaders_and_four_week_rank():
    market = _build_market("kr", _synthetic_rows())

    assert market.state == "ready"
    assert len(market.sectors) == 4
    strongest = market.sectors[0]
    assert strongest.sector_key == "tech"
    assert strongest.strength_score.value is not None
    assert 0 <= strongest.strength_score.value <= 100
    assert strongest.returns["1w"].value is not None
    assert strongest.returns["ytd"].value is not None
    assert strongest.above_50d_pct.value == 100
    assert len(strongest.leaders) == 3
    assert strongest.rank_change_4w is not None


def test_unavailable_period_is_null_with_reason_not_zero():
    market = _build_market("kr", _synthetic_rows(sessions=80))
    sector = market.sectors[0]

    assert sector.returns["1y"].value is None
    assert sector.returns["1y"].reason == "insufficient_history"
    assert sector.strength_score.value is None


def test_us_is_withheld_when_symbol_sector_coverage_is_below_threshold():
    rows = _synthetic_rows(sessions=10)
    for row in rows:
        if row["sector_key"] in {"energy", "finance"}:
            row["sector_key"] = None
            row["sector_name"] = None

    market = _build_market("us", rows)

    assert market.state == "insufficient_sector_coverage"
    assert market.reason == "symbol_sector_mapping_below_threshold"
    assert market.sectors == []


def test_us_daily_bars_keep_their_utc_session_date():
    assert "(c.time AT TIME ZONE 'UTC')::date AS session_date" in _MARKET_SQL["us"]
    assert "AT TIME ZONE 'America/New_York'" not in _MARKET_SQL["us"]


@pytest.mark.asyncio
async def test_read_only_transaction_is_the_first_statement():
    statements = []

    class FakeSession:
        async def execute(self, statement):
            statements.append(str(statement))
            return SimpleNamespace(scalar_one=lambda: "on")

    await _begin_read_only(FakeSession())

    assert statements == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SHOW transaction_read_only",
    ]


def test_invest_endpoint_is_session_authenticated_and_has_typed_response():
    route = next(
        route
        for route in invest_router.routes
        if route.path == "/invest/api/sector-strength"
    )

    assert route.response_model is SectorStrengthResponse
    assert get_authenticated_user in {
        dependency.call for dependency in route.dependant.dependencies
    }

from __future__ import annotations

from datetime import date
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
from app.services.market_events.session_calendar import trading_sessions_in_range


def _synthetic_rows(*, sessions: int = 280):
    weekdays = trading_sessions_in_range("kr", date(2025, 1, 1), date(2027, 1, 1))[
        :sessions
    ]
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
    assert strongest.leaders_reason is None
    assert strongest.rank_change_4w is not None


def test_unavailable_period_is_null_with_reason_not_zero():
    market = _build_market("kr", _synthetic_rows(sessions=200))
    sector = market.sectors[0]

    assert sector.returns["1y"].value is None
    assert sector.returns["1y"].reason == "insufficient_history"
    assert sector.strength_score.value is None
    assert sector.strength_score.reason == "insufficient_history"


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


def test_us_return_prices_use_one_basis_for_the_full_window():
    assert "bool_and(b.adj_close IS NOT NULL) OVER ()" in _MARKET_SQL["us"]
    assert "LIMIT 300" in _MARKET_SQL["us"]
    assert "COALESCE(c.adj_close, c.close)" not in _MARKET_SQL["us"]


def test_session_axis_keeps_sessions_missing_from_every_symbol():
    sessions = trading_sessions_in_range("kr", date(2025, 1, 6), date(2025, 1, 20))
    rows = []
    for sector, (start_price, end_price) in zip(
        ("tech", "health", "finance"), ((80, 120), (90, 108), (100, 110)), strict=True
    ):
        for session, close in (
            (sessions[0], start_price),
            (sessions[-6], 100),
            (sessions[-1], end_price),
        ):
            rows.append(
                {
                    "symbol": f"{sector}-one",
                    "symbol_name": sector,
                    "sector_key": sector,
                    "sector_name": sector,
                    "session_date": session,
                    "close_price": close,
                    "return_price": close,
                }
            )

    market = _build_market("kr", rows)

    assert market.as_of == sessions[-1]
    tech = next(sector for sector in market.sectors if sector.sector_key == "tech")
    assert tech.returns["1w"].value == pytest.approx(20.0)


def test_daily_leaders_require_the_exact_previous_exchange_session():
    sessions = trading_sessions_in_range("kr", date(2025, 1, 6), date(2025, 1, 8))
    rows = []
    for sector in ("tech", "health", "finance"):
        for session, close in ((sessions[0], 100.0), (sessions[2], 120.0)):
            rows.append(
                {
                    "symbol": f"{sector}-one",
                    "symbol_name": sector,
                    "sector_key": sector,
                    "sector_name": sector,
                    "session_date": session,
                    "close_price": close,
                    "return_price": close,
                }
            )

    market = _build_market("kr", rows)

    assert all(sector.leaders == [] for sector in market.sectors)
    assert all(
        sector.leaders_reason == "no_previous_session_bars" for sector in market.sectors
    )


def test_daily_leaders_report_missing_current_session_bars():
    sessions = trading_sessions_in_range("kr", date(2025, 1, 6), date(2025, 1, 8))
    rows = []
    for sector in ("tech", "health", "finance"):
        member_sessions = sessions[:2] if sector == "tech" else sessions[1:]
        for session, close in zip(member_sessions, (100.0, 120.0), strict=True):
            rows.append(
                {
                    "symbol": f"{sector}-one",
                    "symbol_name": sector,
                    "sector_key": sector,
                    "sector_name": sector,
                    "session_date": session,
                    "close_price": close,
                    "return_price": close,
                }
            )

    market = _build_market("kr", rows)
    tech = next(sector for sector in market.sectors if sector.sector_key == "tech")
    health = next(sector for sector in market.sectors if sector.sector_key == "health")

    assert tech.leaders == []
    assert tech.leaders_reason == "no_current_session_bars"
    assert health.leaders
    assert health.leaders_reason is None


@pytest.mark.asyncio
async def test_read_only_transaction_is_the_first_statement():
    statements = []

    class FakeSession:
        async def execute(self, statement):
            statements.append(str(statement))
            return SimpleNamespace(scalar_one=lambda: "on")

    await _begin_read_only(FakeSession())

    assert statements == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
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

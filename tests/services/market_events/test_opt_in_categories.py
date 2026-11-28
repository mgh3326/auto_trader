"""hk 7188: category-less readers leave opt-in categories out (no database)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg

from app.services.market_events import collection
from app.services.market_events.query_service import MarketEventsQueryService
from app.services.market_events.taxonomy import CATEGORIES, OPT_IN_CATEGORIES
from app.services.retro_v1 import retro_symbol_events as rse
from app.services.retro_v1.market import select_market
from app.services.spike_attribution.materials import _load_market_event_evidence
from tests.services.retro_v1.symbol_events_support import CUTOFF
from tests.services.spike_attribution.test_attribute import make_event

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 20)
#: The protocol limit asyncpg enforces on one statement.
BIND_LIMIT = 32767


def _sql(statement: Any) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    """Answers the events query, then one query per values statement."""

    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.statements: list[Any] = []
        self.value_binds: list[int] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        self.statements.append(statement)
        if len(self.statements) == 1:
            return _Result(self.events)
        compiled = statement.compile(
            dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
        )
        self.value_binds.append(len(compiled.params))
        return _Result(
            [
                SimpleNamespace(
                    event_id=event_id,
                    metric_name="eps",
                    period=None,
                    actual=None,
                    forecast=None,
                    previous=None,
                    revised_previous=None,
                    unit=None,
                    surprise=None,
                    surprise_pct=None,
                    released_at=None,
                    value_details=None,
                )
                for event_id in compiled.params.values()
            ]
        )


def _event(event_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=event_id,
        category="earnings",
        market="us",
        country="US",
        currency="USD",
        symbol="NVDA",
        company_name=None,
        title=None,
        event_date=DAY,
        release_time_utc=None,
        time_hint=None,
        importance=None,
        status="released",
        source="finnhub",
        source_event_id=str(event_id),
        source_url=None,
        fiscal_year=None,
        fiscal_quarter=None,
    )


def test_news_reaction_is_the_opt_in_category() -> None:
    assert OPT_IN_CATEGORIES == {"news_reaction"}
    assert OPT_IN_CATEGORIES <= CATEGORIES


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "benzinga"])
async def test_a_category_less_read_excludes_news_reaction(source) -> None:
    ranged, daily = _Session([]), _Session([])

    await MarketEventsQueryService(ranged).list_for_range(DAY, DAY, source=source)
    await MarketEventsQueryService(daily).list_for_date(DAY, market="us")

    for session in (ranged, daily):
        (statement,) = session.statements
        assert "market_events.category NOT IN ('news_reaction')" in _sql(statement)


@pytest.mark.asyncio
async def test_an_explicit_category_still_returns_news_reaction() -> None:
    session = _Session([])

    await MarketEventsQueryService(session).list_for_range(
        DAY, DAY, category="news_reaction"
    )

    sql = _sql(session.statements[0])
    assert "market_events.category = 'news_reaction'" in sql
    assert "NOT IN" not in sql


@pytest.mark.asyncio
async def test_a_large_range_reads_values_under_the_bind_limit() -> None:
    session = _Session([_event(n) for n in range(1, 40_001)])

    response = await MarketEventsQueryService(session).list_for_range(DAY, DAY)

    # One statement per event id would need 40,000 arguments.
    assert len(session.value_binds) > 1
    assert max(session.value_binds) <= BIND_LIMIT
    assert sum(session.value_binds) == 40_000
    assert response.count == 40_000
    assert all(len(event.values) == 1 for event in response.events)


def test_retro_symbol_events_excludes_news_reaction() -> None:
    market = select_market("NVDA", "us")

    sql = _sql_params(rse.events_statement(market, ("NVDA",), DAY, DAY, CUTOFF))

    assert "market_events.category NOT IN" in sql[0]
    assert "news_reaction" in sql[1]


def _sql_params(statement: Any) -> tuple[str, list[Any]]:
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    return str(compiled), list(compiled.params.values())


def test_collection_coverage_ignores_news_reaction_partitions() -> None:
    for statement in collection.partition_statements("us", ("benzinga",), DAY, DAY, 10):
        sql, params = _sql_params(statement)
        assert "market_event_ingestion_partitions.category NOT IN" in sql
        assert "news_reaction" in params


@pytest.mark.asyncio
async def test_spike_attribution_evidence_excludes_news_reaction() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Db:
        async def execute(self, statement: Any, params: Any = None) -> Any:
            calls.append((str(statement), dict(params or {})))
            return _Rows()

    class _Rows(list):
        def all(self) -> list[Any]:
            return []

    await _load_market_event_evidence(_Db(), make_event())

    sql, params = calls[-1]
    assert "FROM market_events" in sql
    assert "category <> ALL(CAST(:opt_in AS text[]))" in sql
    assert params["opt_in"] == ["news_reaction"]

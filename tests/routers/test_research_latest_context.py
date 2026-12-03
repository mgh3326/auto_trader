from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.routers import research_latest_context as context
from app.services.market_events.expected_sources import expected_sources_for_date

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
HEADER = "X-Research-Minutes-Ingest-Token"
TOKEN = "test-machine-token"
PATH = "/trading/api/research-minutes/latest-context"
STAMP = datetime(2026, 12, 3, 1, tzinfo=UTC)


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


def _empty_daily(*, missing: bool = False):
    return {
        "investor_groups": {
            "value": {"KOSPI": None, "KOSDAQ": None},
            "reason": "investor_groups_missing" if missing else None,
        },
        "investor_intraday": {
            "value": {"KRX_KOSPI": None, "KRX_KOSDAQ": None},
            "reason": "intraday_missing" if missing else None,
        },
    }


def _signals(**blocks):
    return {
        "reference": blocks.get("reference", {}),
        "risk": blocks.get("risk", {}),
    }


def _complete_coverage(start: date, end: date):
    partitions = []
    day = start
    while day <= end:
        for source, category, market in expected_sources_for_date(day):
            partitions.append(
                SimpleNamespace(
                    source=source,
                    category=category,
                    market=market,
                    partitionDate=day,
                    status="succeeded",
                    eventCount=0,
                    finishedAt=STAMP,
                )
            )
        day += timedelta(days=1)
    return SimpleNamespace(partitions=partitions)


async def test_news_distinguishes_confirmed_empty_stale_cache_and_failure(monkeypatch):
    monkeypatch.setattr(
        context,
        "handle_get_news",
        AsyncMock(
            return_value={
                "symbol_state": "no_items",
                "news": [],
                "provider_attempts": 1,
            }
        ),
    )
    empty, calls = await context._news("005930", "kr")
    assert (empty.status, empty.items, empty.source, calls) == (
        "confirmed_none",
        [],
        "naver",
        1,
    )

    stored = {"title": "old", "first_received_at": STAMP.isoformat()}
    monkeypatch.setattr(
        context,
        "handle_get_news",
        AsyncMock(
            return_value={
                "symbol_state": "stale_copy",
                "degraded": True,
                "fetch_error": "TimeoutError",
                "provider_attempts": 3,
                "news": [stored],
            }
        ),
    )
    stale, calls = await context._news("005930", "kr")
    assert (stale.status, stale.error_class, stale.basis_time, calls) == (
        "stale",
        "TimeoutError",
        STAMP,
        3,
    )
    assert stale.items == [stored]

    monkeypatch.setattr(
        context, "handle_get_news", AsyncMock(side_effect=TimeoutError())
    )
    failed, calls = await context._news("005930", "kr")
    assert (failed.status, failed.error_class, calls) == (
        "not_confirmed",
        "TimeoutError",
        0,
    )


async def test_disclosures_status_basis_and_provider_attempts(monkeypatch):
    monkeypatch.setattr(
        context,
        "get_disclosures_impl",
        AsyncMock(
            return_value={
                "success": True,
                "filings": [{"first_received_at": STAMP.isoformat()}],
                "provider_attempts": 2,
            }
        ),
    )
    found, calls = await context._disclosures("005930", "kr")
    assert (found.status, found.source, found.basis_time, calls) == (
        "ok",
        "dart",
        STAMP,
        2,
    )
    monkeypatch.setattr(
        context,
        "get_disclosures_impl",
        AsyncMock(
            return_value={"success": True, "filings": [], "provider_attempts": 2}
        ),
    )
    empty, calls = await context._disclosures("005930", "kr")
    assert (empty.status, empty.source, calls) == ("confirmed_none", "dart", 2)
    monkeypatch.setattr(
        context,
        "get_disclosures_impl",
        AsyncMock(return_value={"success": False, "provider_attempts": 0}),
    )
    failed, calls = await context._disclosures("005930", "kr")
    assert (failed.status, failed.error_class, calls) == (
        "not_confirmed",
        "Unavailable",
        0,
    )
    unsupported, calls = await context._disclosures("AAPL", "us")
    assert (unsupported.status, unsupported.source, calls) == (
        "unsupported",
        "dart",
        0,
    )


async def test_calendar_requires_successful_coverage_to_confirm_none(monkeypatch):
    class EmptyEvents:
        def __init__(self, _db):
            pass

        async def list_for_range(self, *_args, **_kwargs):
            return SimpleNamespace(events=[])

    class CompleteCoverage:
        def __init__(self, _db):
            pass

        async def get_coverage_matrix(self, start, end, **_kwargs):
            return _complete_coverage(start, end)

    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "MarketEventsQueryService", EmptyEvents)
    monkeypatch.setattr(context, "MarketEventsFreshnessService", CompleteCoverage)
    empty, calls = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert (empty.status, empty.source, empty.basis_time, calls) == (
        "confirmed_none",
        "market_events",
        STAMP,
        0,
    )

    class MissingCoverage(CompleteCoverage):
        async def get_coverage_matrix(self, *_args, **_kwargs):
            return SimpleNamespace(partitions=[])

    monkeypatch.setattr(context, "MarketEventsFreshnessService", MissingCoverage)
    not_confirmed, _ = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert (not_confirmed.status, not_confirmed.error_class) == (
        "not_confirmed",
        "CoverageIncomplete",
    )


async def test_calendar_scope_and_basis_time_are_retained(monkeypatch):
    event = SimpleNamespace(
        category="earnings",
        source="finnhub",
        first_received_at=STAMP,
        model_dump=lambda **_kwargs: {
            "category": "earnings",
            "symbol": "005930",
            "source": "finnhub",
            "first_received_at": STAMP.isoformat(),
        },
    )

    class EventQuery:
        def __init__(self, _db):
            pass

        async def list_for_range(self, *_args, **_kwargs):
            return SimpleNamespace(events=[event])

    class CompleteCoverage:
        def __init__(self, _db):
            pass

        async def get_coverage_matrix(self, start, end, **_kwargs):
            return _complete_coverage(start, end)

    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "MarketEventsQueryService", EventQuery)
    monkeypatch.setattr(context, "MarketEventsFreshnessService", CompleteCoverage)
    result, _ = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert (result.status, result.source, result.basis_time) == (
        "ok",
        "market_events",
        STAMP,
    )


async def test_flows_require_rows_and_use_missing_reasons(monkeypatch):
    monkeypatch.setattr(context, "today_kst", lambda: date(2026, 12, 3))
    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(
        context, "read_latest_investor_context", AsyncMock(return_value=_empty_daily())
    )
    monkeypatch.setattr(
        context,
        "handle_get_kr_flow_signals",
        AsyncMock(
            return_value=_signals(
                reference={
                    "kis_broker_window": {
                        "status": "empty",
                        "data": {"buyers": [], "sellers": []},
                        "provider_attempts": 1,
                    },
                    "toss_investor_rankings": {
                        "status": "empty",
                        "data": {"foreign": {"buy": [], "sell": []}},
                        "provider_attempts": 1,
                    },
                },
                risk={
                    "kis_vi_status": {
                        "status": "empty",
                        "data": [],
                        "provider_attempts": 1,
                    }
                },
            )
        ),
    )
    empty, calls = await context._investor_flows("005930", "kr")
    assert (empty.status, empty.items, calls) == ("confirmed_none", [], 3)

    monkeypatch.setattr(
        context,
        "read_latest_investor_context",
        AsyncMock(return_value=_empty_daily(missing=True)),
    )
    failed, _ = await context._investor_flows("005930", "kr")
    assert (failed.status, failed.error_class) == (
        "not_confirmed",
        "StoredDataUnavailable",
    )


async def test_flows_market_rankings_do_not_become_symbol_evidence(monkeypatch):
    monkeypatch.setattr(context, "today_kst", lambda: date(2026, 12, 3))
    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(
        context, "read_latest_investor_context", AsyncMock(return_value=_empty_daily())
    )
    monkeypatch.setattr(
        context,
        "handle_get_kr_flow_signals",
        AsyncMock(
            return_value=_signals(
                reference={
                    "toss_investor_rankings": {
                        "status": "ok",
                        "as_of": STAMP.isoformat(),
                        "data": {
                            "foreign": {"buy": [{"symbol": "000660"}], "sell": []}
                        },
                        "provider_attempts": 1,
                    }
                }
            )
        ),
    )
    result, calls = await context._investor_flows("005930", "kr")
    assert result.status == "ok" and calls == 1
    assert len(result.items) == 1
    assert result.items[0]["scope"] == "market"
    assert result.items[0]["source"] == "toss_investor_rankings"


async def test_flows_keep_stored_rows_when_symbol_lookup_fails(monkeypatch):
    stored = {
        "investor_groups": {
            "value": {
                "KOSPI": [
                    {
                        "investor_code": "8000",
                        "net_amount": "1200",
                        "amount_unit": "KRW",
                        "quantity_unit": "shares",
                        "basis": "confirmed",
                        "trade_date": "2026-12-02",
                        "first_received_at": STAMP.isoformat(),
                    }
                ],
                "KOSDAQ": None,
            },
            "reason": None,
        },
        "investor_intraday": {"value": {}, "reason": "intraday_missing"},
    }
    monkeypatch.setattr(context, "today_kst", lambda: date(2026, 12, 3))
    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(
        context, "read_latest_investor_context", AsyncMock(return_value=stored)
    )
    monkeypatch.setattr(
        context,
        "handle_get_kr_flow_signals",
        AsyncMock(side_effect=ValueError("narrow six-digit input")),
    )
    result, calls = await context._investor_flows("0256C0", "kr")
    assert result.status == "stale" and calls == 0
    assert result.error_class == "ValueError"
    assert result.items[0]["basis"] == "confirmed"
    assert result.items[0]["scope"] == "market"
    assert result.basis_time == STAMP


async def test_blank_symbol_is_rejected_before_reads(monkeypatch):
    reads = AsyncMock(side_effect=AssertionError("read must not run"))
    monkeypatch.setattr(context, "handle_get_news", reads)
    with pytest.raises(HTTPException) as error:
        await context.get_latest_research_context("kr", "   ")
    assert error.value.status_code == 422
    reads.assert_not_awaited()


async def test_route_keeps_existing_fields_and_serializes_provenance(monkeypatch):
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", HEADER)
    stale = context.LatestContextPart(
        status="stale",
        items=[{"title": "stored"}],
        source="naver",
        basis_time=STAMP,
        error_class="TimeoutError",
    )
    monkeypatch.setattr(context, "_news", AsyncMock(return_value=(stale, 2)))
    monkeypatch.setattr(
        context,
        "_disclosures",
        AsyncMock(
            return_value=(
                context.LatestContextPart(status="unsupported", source="dart"),
                0,
            )
        ),
    )
    monkeypatch.setattr(
        context,
        "_calendar",
        AsyncMock(
            return_value=(
                context.LatestContextPart(
                    status="confirmed_none", source="market_events", basis_time=STAMP
                ),
                0,
            )
        ),
    )
    monkeypatch.setattr(
        context,
        "_investor_flows",
        AsyncMock(
            return_value=(
                context.LatestContextPart(
                    status="not_confirmed",
                    source=["kr_market_daily"],
                    error_class="TimeoutError",
                ),
                0,
            )
        ),
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get(
            PATH,
            params={"market": "kr", "symbol": "005930"},
            headers={HEADER: TOKEN},
        )
    assert response.status_code == 200
    payload = response.json()
    assert {
        "market",
        "symbol",
        "read_at",
        "news",
        "disclosures",
        "calendar_events",
        "investor_flows",
        "provider_calls",
    } <= payload.keys()
    assert payload["provider_calls"] == 2
    assert payload["news"]["status"] == "stale"
    assert payload["news"]["source"] == "naver"
    assert (
        datetime.fromisoformat(payload["news"]["basis_time"].replace("Z", "+00:00"))
        == STAMP
    )
    assert payload["investor_flows"]["status"] == "not_confirmed"


async def test_us_market_unsupported_parts_are_closed():
    disclosures, disclosure_calls = await context._disclosures("AAPL", "us")
    flows, flow_calls = await context._investor_flows("AAPL", "us")
    assert disclosures.status == flows.status == "unsupported"
    assert disclosures.source == "dart" and flows.source == "kr_market_daily"
    assert disclosure_calls == flow_calls == 0


async def test_machine_auth_refuses_before_any_read(monkeypatch):
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", HEADER)
    read = AsyncMock(side_effect=AssertionError("read must not run"))
    monkeypatch.setattr(context, "handle_get_news", read)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.cookies.set("session", "session-cookie")
        response = await client.get(PATH, params={"market": "kr", "symbol": "005930"})
    assert response.status_code == 401
    read.assert_not_awaited()

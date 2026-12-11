from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.mcp_server.tooling import kr_flow_signals as flow_signals
from app.routers import research_latest_context as context
from app.schemas.market_events import MarketEventResponse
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
        if day >= date(2026, 12, 3):  # KR DART collection stops before the current day.
            day += timedelta(days=1)
            continue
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

    cached = MarketEventResponse(
        category="disclosure",
        market="kr",
        symbol="005930",
        event_date=date(2026, 12, 2),
        source="dart",
        first_received_at=STAMP,
        updated_at=STAMP,
    )

    class StoredDisclosures:
        def __init__(self, _db):
            pass

        async def list_for_range(self, *_args, **_kwargs):
            return SimpleNamespace(events=[cached])

    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "MarketEventsQueryService", StoredDisclosures)
    monkeypatch.setattr(
        context,
        "get_disclosures_impl",
        AsyncMock(
            return_value={
                "success": False,
                "error": "provider unavailable",
                "provider_attempts": 1,
            }
        ),
    )
    stale, calls = await context._disclosures("005930", "kr")
    assert stale.status == "stale" and calls == 1
    assert stale.error_class == "ProviderError"
    assert stale.basis_time == STAMP and len(stale.items) == 1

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
    event = MarketEventResponse(
        category="earnings",
        market="kr",
        event_date=date(2026, 12, 2),
        symbol="005930",
        source="finnhub",
        first_received_at=STAMP,
        updated_at=STAMP,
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


async def test_calendar_preserves_events_when_coverage_read_fails(monkeypatch):
    event = MarketEventResponse(
        category="earnings",
        market="kr",
        event_date=date(2026, 12, 2),
        symbol="005930",
        source="finnhub",
        first_received_at=STAMP,
        updated_at=STAMP,
    )

    class EventQuery:
        def __init__(self, _db):
            pass

        async def list_for_range(self, *_args, **_kwargs):
            return SimpleNamespace(events=[event])

    class BrokenCoverage:
        def __init__(self, _db):
            pass

        async def get_coverage_matrix(self, *_args, **_kwargs):
            raise OSError("coverage unavailable")

    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "MarketEventsQueryService", EventQuery)
    monkeypatch.setattr(context, "MarketEventsFreshnessService", BrokenCoverage)
    result, _ = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert result.status == "stale"
    assert result.error_class == "OSError"
    assert result.basis_time == STAMP
    assert len(result.items) == 1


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
    assert result.status == "confirmed_none" and calls == 1
    assert len(result.items) == 1
    assert result.items[0]["scope"] == "market"
    assert result.items[0]["source"] == "toss_investor_rankings"


async def test_market_ranking_does_not_mask_symbol_flow_failure(monkeypatch):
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
                    "toss_short_selling": {
                        "status": "error",
                        "error_class": "TimeoutError",
                        "provider_attempts": 1,
                    },
                    "toss_investor_rankings": {
                        "status": "ok",
                        "as_of": STAMP.isoformat(),
                        "data": {
                            "foreign": {"buy": [{"symbol": "000660"}], "sell": []}
                        },
                        "provider_attempts": 1,
                    },
                }
            )
        ),
    )
    result, calls = await context._investor_flows("005930", "kr")
    assert result.status == "not_confirmed" and calls == 2
    assert result.error_class == "TimeoutError"
    assert len(result.items) == 1 and result.items[0]["scope"] == "market"


async def test_flow_attempts_count_each_send_and_not_presend_failures():
    class SendSurface:
        def __init__(self):
            self.calls = 0

        async def request(self, *_args, **_kwargs):
            self.calls += 1
            return None

    class KISSurface:
        def __init__(self):
            self.calls = 0

        async def _execute_http_request(self, *_args, **_kwargs):
            self.calls += 1
            return None

    toss = SimpleNamespace(_client=SendSurface())
    kis = KISSurface()
    flow_signals._install_provider_attempt_observers(kis, toss)

    async def retried_reads():
        await toss._client.request("GET", "/retry-1")
        await toss._client.request("GET", "/retry-2")
        await kis._execute_http_request("GET", "/kis-read")
        return {"data": []}

    retried = await flow_signals._source_result(retried_reads(), lambda value: value)
    assert retried["provider_attempts"] == 3
    assert (toss._client.calls, kis.calls) == (2, 1)

    async def pre_send_failure():
        raise ValueError("credential rejected before send")

    failed = await flow_signals._source_result(pre_send_failure(), lambda value: value)
    assert failed["status"] == "error"
    assert failed["provider_attempts"] == 0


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
    extra = AsyncMock(
        return_value=(
            (context.LatestContextPart(status="ok", source="fnguide"), 3),
            (context.LatestContextPart(status="stale", source="toss"), 1),
        )
    )
    monkeypatch.setattr(context, "read_symbol_extras", extra)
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
        key: payload[key]
        for key in (
            "market",
            "symbol",
            "news",
            "disclosures",
            "calendar_events",
            "investor_flows",
        )
    } == {
        "market": "kr",
        "symbol": "005930",
        "news": {
            "status": "stale",
            "items": [{"title": "stored"}],
            "error_class": "TimeoutError",
            "source": "naver",
            "basis_time": "2026-12-03T01:00:00Z",
        },
        "disclosures": {
            "status": "unsupported",
            "items": [],
            "error_class": None,
            "source": "dart",
            "basis_time": None,
        },
        "calendar_events": {
            "status": "confirmed_none",
            "items": [],
            "error_class": None,
            "source": "market_events",
            "basis_time": "2026-12-03T01:00:00Z",
        },
        "investor_flows": {
            "status": "not_confirmed",
            "items": [],
            "error_class": "TimeoutError",
            "source": ["kr_market_daily"],
            "basis_time": None,
        },
    }
    assert payload["provider_calls"] == 6
    assert payload["fundamentals"]["source"] == "fnguide"
    assert payload["short_credit"]["source"] == "toss"
    assert extra.await_args.args[:2] == ("005930", "kr")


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


async def test_us_symbol_extras_are_unsupported():
    result = await context.read_symbol_extras("AAPL", "us", STAMP)
    assert [(part.status, calls) for part, calls in result] == [
        ("unsupported", 0),
        ("unsupported", 0),
    ]

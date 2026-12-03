from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.routers import research_latest_context as context

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
HEADER = "X-Research-Minutes-Ingest-Token"
TOKEN = "test-machine-token"
PATH = "/trading/api/research-minutes/latest-context"


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


async def test_news_confirmed_none_and_not_confirmed(monkeypatch):
    monkeypatch.setattr(
        context,
        "handle_get_news",
        AsyncMock(return_value={"symbol_state": "no_items", "news": []}),
    )
    empty, calls = await context._news("005930", "kr")
    assert (empty.status, empty.items, calls) == ("confirmed_none", [], 1)
    monkeypatch.setattr(
        context, "handle_get_news", AsyncMock(side_effect=TimeoutError())
    )
    failed, _ = await context._news("005930", "kr")
    assert (failed.status, failed.error_class) == ("not_confirmed", "TimeoutError")


async def test_disclosures_confirmed_none_and_not_confirmed(monkeypatch):
    monkeypatch.setattr(
        context,
        "get_disclosures_impl",
        AsyncMock(return_value={"success": True, "filings": []}),
    )
    empty, _ = await context._disclosures("005930", "kr")
    assert empty.status == "confirmed_none"
    monkeypatch.setattr(
        context, "get_disclosures_impl", AsyncMock(return_value={"success": False})
    )
    failed, _ = await context._disclosures("005930", "kr")
    assert (failed.status, failed.error_class) == ("not_confirmed", "Unavailable")


async def test_calendar_confirmed_none_and_not_confirmed(monkeypatch):
    class EmptyEvents:
        def __init__(self, _db):
            pass

        async def list_for_range(self, *_args, **_kwargs):
            return SimpleNamespace(events=[])

    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "MarketEventsQueryService", EmptyEvents)
    empty, _ = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert empty.status == "confirmed_none"

    def broken_session():
        raise OSError("database detail")

    monkeypatch.setattr(context, "AsyncSessionLocal", broken_session)
    failed, _ = await context._calendar(
        "005930", "kr", datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert (failed.status, failed.error_class) == ("not_confirmed", "OSError")


async def test_flows_confirmed_none_and_not_confirmed(monkeypatch):
    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(
        context,
        "read_market_daily_context",
        AsyncMock(
            return_value={
                "investor_groups": {"value": {"KOSPI": None, "KOSDAQ": None}},
                "investor_intraday": {"value": {}},
            }
        ),
    )
    monkeypatch.setattr(
        context,
        "handle_get_kr_flow_signals",
        AsyncMock(
            return_value={
                "reference": {"toss_short_selling": {"status": "empty", "data": []}},
                "risk": {"kis_vi_status": {"status": "empty", "data": []}},
            }
        ),
    )
    empty, _ = await context._investor_flows("005930", "kr")
    assert empty.status == "confirmed_none"

    def broken_session():
        raise OSError("database detail")

    monkeypatch.setattr(context, "AsyncSessionLocal", broken_session)
    failed, _ = await context._investor_flows("005930", "kr")
    assert (failed.status, failed.error_class) == ("not_confirmed", "OSError")


async def test_flows_preserve_daily_basis_and_intraday_units(monkeypatch):
    daily = {
        "investor_groups": {
            "value": {
                "KOSPI": [
                    {
                        "investor_code": "8000",
                        "net_amount": "1200",
                        "amount_unit": "KRW",
                        "quantity_unit": "shares",
                        "basis": "confirmed",
                        "first_received_at": "2026-12-02T01:05:00+00:00",
                    }
                ],
                "KOSDAQ": None,
            }
        },
        "investor_intraday": {"value": {}},
    }
    intraday = {
        "investor_groups": {"value": {"KOSPI": None, "KOSDAQ": None}},
        "investor_intraday": {
            "value": {
                "KRX_KOSPI": {
                    "provider_at": "2026-12-03T10:00:00+09:00",
                    "groups": [
                        {
                            "investor_code": "8000",
                            "net_amount": "900",
                            "amount_unit": "KRW",
                            "quantity_unit": "shares",
                        }
                    ],
                }
            }
        },
    }
    monkeypatch.setattr(context, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(context, "today_kst", lambda: date(2026, 12, 3))
    monkeypatch.setattr(
        context,
        "previous_trading_session",
        lambda _market, _date: date(2026, 12, 2),
    )
    monkeypatch.setattr(
        context,
        "read_market_daily_context",
        AsyncMock(side_effect=[daily, intraday]),
    )
    monkeypatch.setattr(
        context,
        "handle_get_kr_flow_signals",
        AsyncMock(return_value={"reference": {}, "risk": {}}),
    )

    result, calls = await context._investor_flows("005930", "kr")
    assert result.status == "ok" and calls == 0
    assert result.items[0]["basis"] == "confirmed"
    assert result.items[0]["unit"] == {"amount": "KRW", "quantity": "shares"}
    assert result.items[0]["provisional"] is False
    assert result.items[1]["kind"] == "latest_intraday_snapshot"
    assert result.items[1]["provisional"] is True


async def test_us_market_unsupported_parts_are_closed(monkeypatch):
    disclosures, disclosure_calls = await context._disclosures("AAPL", "us")
    flows, flow_calls = await context._investor_flows("AAPL", "us")
    assert disclosures.status == flows.status == "unsupported"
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

"""Service assembly and the machine-token route (hk 8849)."""

import datetime as dt
import time
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.routers import research_market_context as route
from app.services.market_context import engine, service
from app.services.market_context.engine import Observation, PartSpec

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)
HEADER = "X-Research-Minutes-Ingest-Token"
TOKEN = "test-machine-token"
PATH = "/trading/api/research-minutes/market-context"


def _spec(name, *, rows=(), fetch_error=None, fetched=None, store=None):
    store = store if store is not None else list(rows)

    async def read(as_of):
        return [r for r in store if r.event_time <= as_of]

    async def fetch(_as_of, on_send):
        on_send()
        if fetch_error:
            raise fetch_error
        store.extend(fetched or [])

    return PartSpec(
        name=name,
        source=name,
        provider="usdm_public",
        fetch_cost=1,
        read=read,
        fetch=fetch,
        is_fresh=lambda items, as_of: (
            max(o.event_time for o in items) >= as_of - dt.timedelta(hours=1)
        ),
    )


def _obs(event, known):
    return Observation(event_time=event, known_at=known, data={"v": "1"})


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(engine, "_LIMITERS", {})
    monkeypatch.setitem(engine._PROVIDER_INTERVALS, "usdm_public", 0.0)


async def _read(market, symbol, as_of, specs):
    return await service.read_market_context(
        market,
        symbol,
        as_of,
        spec_factory=lambda *_a: specs,
        now=lambda: NOW,
    )


def _all_unsupported(**overrides):
    base = {
        name: engine.unsupported_part("market_not_supported")
        for name in service.PART_NAMES
    }
    base.update(overrides)
    return base


async def test_one_part_failing_leaves_the_other_parts_and_the_response_intact():
    fresh = _obs(NOW - dt.timedelta(minutes=5), NOW - dt.timedelta(minutes=4))
    specs = _all_unsupported(
        funding_rate=_spec("funding", rows=[fresh]),
        open_interest=_spec("oi", fetch_error=RuntimeError("boom")),
    )
    result = await _read("crypto", "btc", None, specs)
    assert (
        result.funding_rate.status == "ok" and result.funding_rate.provider_calls == 0
    )
    assert result.open_interest.status == "not_available"
    assert result.open_interest.reason == "provider_error"
    assert result.provider_calls == 1
    assert result.live is True and result.as_of == NOW


async def test_parts_of_another_market_are_returned_unsupported_with_a_reason():
    result = await _read("crypto", "BTC", None, _all_unsupported())
    for name in (
        "symbol_investor_flow",
        "market_investor_flow",
        "program_trading",
        "short_credit",
    ):
        part = getattr(result, name)
        assert part.status == "unsupported"
        assert part.reason == "market_not_supported" and part.items == []


async def test_default_specs_hide_the_other_markets_parts_and_reject_bad_symbols():
    crypto_specs = service.default_specs("crypto", "BTCUSDT", True)
    assert isinstance(crypto_specs["funding_rate"], PartSpec)
    for name in service.PART_NAMES[2:]:
        assert crypto_specs[name].status == "unsupported"
    bad = service.default_specs("crypto", "BTC/USDT", True)
    assert bad["funding_rate"].reason == "symbol_not_supported"

    kr_specs = service.default_specs("kr", "005930", True)
    assert kr_specs["funding_rate"].reason == "market_not_supported"
    assert isinstance(kr_specs["short_credit"], PartSpec)
    assert isinstance(kr_specs["market_investor_flow"], PartSpec)
    odd = service.default_specs("kr", "ABC", True)
    assert odd["symbol_investor_flow"].reason == "symbol_not_supported"
    assert isinstance(odd["program_trading"], PartSpec)  # market-wide: no symbol needed


async def test_kr_numeric_symbol_is_zero_padded():
    assert service.normalize_symbol("kr", "5930") == "005930"
    assert service.normalize_symbol("crypto", "btc") == "BTC"


async def test_past_as_of_marks_a_value_received_later_as_backfilled():
    past = NOW - dt.timedelta(days=3)
    late = _obs(past - dt.timedelta(minutes=2), NOW - dt.timedelta(hours=1))
    specs = _all_unsupported(funding_rate=_spec("funding", rows=[late]))
    result = await _read("crypto", "BTC", past, specs)
    assert result.live is False and result.as_of == past
    assert result.funding_rate.status == "backfilled"
    assert result.funding_rate.backfilled is True


async def test_as_of_within_the_live_tolerance_is_live():
    result = await _read(
        "crypto", "BTC", NOW - dt.timedelta(seconds=90), _all_unsupported()
    )
    assert result.live is True and result.as_of == NOW


async def test_future_and_naive_as_of_are_refused():
    with pytest.raises(service.AsOfInFuture):
        await _read("crypto", "BTC", NOW + dt.timedelta(hours=1), _all_unsupported())
    with pytest.raises(ValueError):
        await _read("crypto", "BTC", dt.datetime(2026, 12, 12, 11), _all_unsupported())


@pytest.fixture
def machine_auth(monkeypatch):
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", HEADER)


async def _get(params, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        return await c.get(
            PATH, params=params, headers={HEADER: TOKEN} if headers is None else headers
        )


async def test_route_refuses_without_the_machine_token_before_any_read(
    monkeypatch, machine_auth
):
    read = AsyncMock(side_effect=AssertionError("read must not run"))
    monkeypatch.setattr(route, "read_market_context", read)
    response = await _get({"market": "kr", "symbol": "005930"}, headers={})
    assert response.status_code == 401
    read.assert_not_awaited()


async def test_route_serializes_the_response_and_rejects_bad_as_of(
    monkeypatch, machine_auth
):
    specs = _all_unsupported()

    async def fake(market, symbol, as_of):
        return await _read(market, symbol, as_of, specs)

    monkeypatch.setattr(route, "read_market_context", fake)
    ok = await _get({"market": "crypto", "symbol": "btc"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["market"] == "crypto" and body["symbol"] == "BTC"
    assert body["funding_rate"]["reason"] == "market_not_supported"
    assert set(service.PART_NAMES) <= set(body)

    naive = await _get(
        {"market": "crypto", "symbol": "BTC", "as_of": "2026-12-01T00:00:00"}
    )
    assert naive.status_code == 422
    future = await _get(
        {"market": "crypto", "symbol": "BTC", "as_of": "2999-01-01T00:00:00+00:00"}
    )
    assert future.status_code == 422
    assert (await _get({"market": "us", "symbol": "AAPL"})).status_code == 422


async def test_deadline_bounds_the_whole_request():
    async def hang(_as_of, _on_send):
        import asyncio

        await asyncio.sleep(10)

    slow = _spec("funding")
    slow = PartSpec(**{**slow.__dict__, "fetch": hang})
    specs = _all_unsupported(funding_rate=slow)
    started = time.monotonic()
    result = await service.read_market_context(
        "crypto",
        "BTC",
        None,
        spec_factory=lambda *_a: specs,
        now=lambda: NOW,
        budget_seconds=0.1,
    )
    assert time.monotonic() - started < 3
    assert result.funding_rate.reason == "deadline_exceeded"

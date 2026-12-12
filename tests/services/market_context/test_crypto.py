"""Binance funding / open-interest parts: collectors over recorded responses (hk 8849)."""

import datetime as dt
import json

import httpx
import pytest

from app.services.external.crypto_insights import CryptoInsightProviderResult
from app.services.market_context import crypto, engine
from app.services.market_context.engine import Observation, resolve_part

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = dt.datetime(2026, 12, 12, 12, 0, 5, tzinfo=dt.UTC)


def _ms(*args):
    return int(dt.datetime(*args, tzinfo=dt.UTC).timestamp() * 1000)


# Response shapes follow the Binance USD-M docs (fundingRate, openInterest, openInterestHist).
FUNDING = [
    {
        "symbol": "BTCUSDT",
        "fundingTime": _ms(2026, 12, 11, 16),
        "fundingRate": "0.00010000",
        "markPrice": "93000.1",
    },
    {
        "symbol": "BTCUSDT",
        "fundingTime": _ms(2026, 12, 12, 0),
        "fundingRate": "-0.00002500",
        "markPrice": "93100.2",
    },
    {
        "symbol": "BTCUSDT",
        "fundingTime": _ms(2026, 12, 12, 8),
        "fundingRate": "0.00000000",
        "markPrice": "93200.3",
    },
]
OI_NOW = {
    "openInterest": "10659.509",
    "symbol": "BTCUSDT",
    "time": _ms(2026, 12, 12, 11, 59, 58),
}
OI_HIST = [
    {
        "symbol": "BTCUSDT",
        "sumOpenInterest": "20403.12",
        "sumOpenInterestValue": "150570784.07",
        "timestamp": _ms(2026, 12, 10, 9, 55),
    }
]


class Recorder:
    """A transport that answers from fixtures and remembers every request."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            body = self.routes.get(request.url.path)
            if body is None:
                return httpx.Response(404)
            if isinstance(body, httpx.Response):
                return body
            return httpx.Response(200, json=body)

        return httpx.MockTransport(handler)


class MemoryStore:
    """Stands in for crypto_insight_snapshots: _store writes, _read_insight_rows reads."""

    def __init__(self):
        self.metrics = []

    async def store(self, result: CryptoInsightProviderResult):
        if not result.metrics:
            if result.warnings:
                raise engine.ProviderFetchError()
            return
        known = {(m.metric, m.symbol, m.observed_at) for m in self.metrics}
        for m in result.metrics:
            if (m.metric, m.symbol, m.observed_at) not in known:
                self.metrics.append(m)

    async def read(self, metric, provider, symbol, as_of):
        out = []
        for m in self.metrics:
            if (m.metric, m.provider, m.symbol) != (metric, provider, symbol):
                continue
            if m.observed_at > as_of:
                continue
            timing = m.raw_payload["timing"]
            out.append(
                Observation(
                    event_time=dt.datetime.fromisoformat(timing["event_at"]),
                    known_at=dt.datetime.fromisoformat(timing["first_available_at"]),
                    data={"symbol": symbol, "value": str(m.value)},
                )
            )
        return out


@pytest.fixture
def memory(monkeypatch):
    store = MemoryStore()
    monkeypatch.setattr(crypto, "_store", store.store)
    monkeypatch.setattr(crypto, "_read_insight_rows", store.read)
    monkeypatch.setattr(engine, "_LIMITERS", {})
    monkeypatch.setitem(engine._PROVIDER_INTERVALS, "usdm_public", 0.0)
    # The collector stamps first_available_at from this clock (the real wall clock in prod).
    monkeypatch.setattr(
        "app.services.external.crypto_insights._utc_now",
        lambda: NOW + dt.timedelta(seconds=1),
    )
    return store


async def _resolve(spec, *, as_of, live, now=lambda: NOW + dt.timedelta(seconds=2)):
    import time

    return await resolve_part(
        spec, as_of=as_of, live=live, deadline=time.monotonic() + 30, now=now
    )


async def test_usdm_symbol_normalization():
    assert crypto.usdm_symbol("btc") == "BTCUSDT"
    assert crypto.usdm_symbol("BTCUSDT") == "BTCUSDT"
    assert crypto.usdm_symbol("KRW-eth") == "ETHUSDT"
    assert crypto.usdm_symbol("BTC/USDT") is None
    assert crypto.usdm_symbol("USDT") is not None  # a coin literally named USDT
    assert crypto.usdm_symbol("") is None


async def test_live_funding_is_fetched_once_stored_and_then_served_from_storage(memory):
    rec = Recorder({"/fapi/v1/fundingRate": FUNDING})
    spec = crypto.funding_spec("BTCUSDT", live=True, transport=rec.transport())
    first = await _resolve(spec, as_of=NOW, live=True)
    assert first.status == "fetched"
    assert first.provider_calls == 1 and len(rec.requests) == 1
    request = rec.requests[0]
    assert request.url.host == "fapi.binance.com" and request.method == "GET"
    assert dict(request.url.params) == {"symbol": "BTCUSDT", "limit": "3"}
    assert not request.headers.get("x-mbx-apikey")  # public endpoint, no key
    assert len(memory.metrics) == 3

    later = NOW + dt.timedelta(minutes=1)  # a later request: the stored print is known
    second = await _resolve(spec, as_of=later, live=True, now=lambda: later)
    assert second.status == "ok" and second.provider_calls == 0
    assert len(rec.requests) == 1  # still only the first request


async def test_past_funding_as_of_asks_for_prints_ending_then_and_is_backfilled(memory):
    past = dt.datetime(2026, 12, 5, 9, 30, tzinfo=dt.UTC)
    prints = [
        {**row, "fundingTime": row["fundingTime"] - 7 * 86400 * 1000} for row in FUNDING
    ]
    rec = Recorder({"/fapi/v1/fundingRate": prints})
    spec = crypto.funding_spec("BTCUSDT", live=False, transport=rec.transport())
    part = await _resolve(spec, as_of=past, live=False)
    assert rec.requests[0].url.params["endTime"] == str(int(past.timestamp() * 1000))
    assert part.status == "backfilled" and part.backfilled is True
    assert part.items[0]["backfilled"] is True
    assert part.provider_calls == 1
    # the provider's settlement time is kept; the receipt (now) is later than as_of
    assert part.items[0]["event_time"].startswith("2026-12-05T08:00")
    assert dt.datetime.fromisoformat(part.items[0]["known_at"]) > past


async def test_funding_provider_failure_is_not_available(memory):
    rec = Recorder({"/fapi/v1/fundingRate": httpx.Response(429)})
    spec = crypto.funding_spec("BTCUSDT", live=True, transport=rec.transport())
    part = await _resolve(spec, as_of=NOW, live=True)
    assert part.status == "not_available" and part.reason == "provider_error"
    assert part.error_class == "ProviderFetchError"
    assert part.provider_calls == 1
    assert memory.metrics == []


async def test_unreadable_funding_payload_is_never_stored_as_a_value(memory):
    bad = [{**FUNDING[0], "fundingRate": "oops"}, *FUNDING[1:]]
    rec = Recorder({"/fapi/v1/fundingRate": bad})
    spec = crypto.funding_spec("BTCUSDT", live=True, transport=rec.transport())
    part = await _resolve(spec, as_of=NOW, live=True)
    assert part.status == "not_available" and memory.metrics == []


async def test_live_open_interest_uses_the_current_endpoint(memory):
    rec = Recorder({"/fapi/v1/openInterest": OI_NOW})
    spec = crypto.open_interest_spec("BTCUSDT", live=True, transport=rec.transport())
    part = await _resolve(spec, as_of=NOW, live=True)
    assert part.status == "fetched" and part.provider_calls == 1
    assert [r.url.path for r in rec.requests] == ["/fapi/v1/openInterest"]
    (metric,) = memory.metrics
    assert metric.metric == "open_interest" and metric.unit == "base_asset"
    assert str(metric.value) == "10659.509"
    timing = metric.raw_payload["timing"]
    assert timing["event_at"] == "2026-12-12T11:59:58+00:00"
    assert timing["source_at"] == timing["event_at"]  # the provider supplied the time
    assert timing["first_available_at"] > timing["event_at"]


async def test_past_open_interest_reads_the_history_bar_and_is_backfilled(memory):
    past = dt.datetime(2026, 12, 10, 10, 0, tzinfo=dt.UTC)
    rec = Recorder({"/futures/data/openInterestHist": OI_HIST})
    spec = crypto.open_interest_spec("BTCUSDT", live=False, transport=rec.transport())
    part = await _resolve(spec, as_of=past, live=False)
    params = dict(rec.requests[0].url.params)
    assert rec.requests[0].url.path == "/futures/data/openInterestHist"
    assert params["period"] == "5m" and params["limit"] == "1"
    assert params["endTime"] == str(int(past.timestamp() * 1000))
    assert part.status == "backfilled" and part.backfilled is True
    assert memory.metrics[0].raw_payload["timing"]["source_at"] is None
    assert memory.metrics[0].raw_payload["notional_usd"] == "150570784.07"


async def test_open_interest_history_older_than_the_provider_keeps_is_no_data(memory):
    rec = Recorder({"/futures/data/openInterestHist": []})
    spec = crypto.open_interest_spec("BTCUSDT", live=False, transport=rec.transport())
    old = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    part = await _resolve(spec, as_of=old, live=False)
    assert part.status == "not_available" and part.reason == "no_data_at_as_of"
    assert part.provider_calls == 1


async def test_redirects_are_not_followed(memory):
    rec = Recorder(
        {
            "/fapi/v1/openInterest": httpx.Response(
                302, headers={"location": "https://evil.example/x"}
            )
        }
    )
    spec = crypto.open_interest_spec("BTCUSDT", live=True, transport=rec.transport())
    part = await _resolve(spec, as_of=NOW, live=True)
    assert part.status == "not_available"
    assert [r.url.host for r in rec.requests] == ["fapi.binance.com"]


async def test_funding_fixture_round_trips_json():
    assert json.loads(json.dumps(FUNDING)) == FUNDING

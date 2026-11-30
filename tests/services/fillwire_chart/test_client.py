"""fillwire chart API client (hk 7491): gate, config checks, wire parsing, closed reasons."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.services.fillwire_chart import client as fillwire

pytestmark = pytest.mark.unit

BASE = "https://fillwire.example.test"


def cfg(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "FILLWIRE_CHART_API_ENABLED": True,
        "FILLWIRE_CHART_API_BASE_URL": BASE,
        "FILLWIRE_CHART_API_TOKEN": "tok-synthetic",
        "FILLWIRE_CHART_API_TIMEOUT_SECONDS": 2.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def fetch(c: SimpleNamespace, handler=None):
    def unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no network call expected")

    return await fillwire.fetch_bars(
        market="kr",
        symbol="005930",
        timeframe="1d",
        limit=5,
        cfg=c,
        transport=transport(handler or unexpected),
    )


async def expect_reason(c: SimpleNamespace, reason: str, handler=None) -> None:
    with pytest.raises(fillwire.FillwireChartError) as exc:
        await fetch(c, handler)
    assert exc.value.reason == reason


@pytest.mark.asyncio
async def test_gate_off_never_touches_the_network() -> None:
    await expect_reason(cfg(FILLWIRE_CHART_API_ENABLED=False), "disabled")


def test_gate_reads_only_the_enabled_flag() -> None:
    assert fillwire.fillwire_chart_enabled(cfg(FILLWIRE_CHART_API_ENABLED=True))
    assert not fillwire.fillwire_chart_enabled(cfg(FILLWIRE_CHART_API_ENABLED=False))
    assert not fillwire.fillwire_chart_enabled(SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"FILLWIRE_CHART_API_BASE_URL": ""},
        {"FILLWIRE_CHART_API_TOKEN": "   "},
        {"FILLWIRE_CHART_API_BASE_URL": "http://fillwire.example.test"},
        {"FILLWIRE_CHART_API_BASE_URL": "https://user:pw@fillwire.example.test"},
        {"FILLWIRE_CHART_API_BASE_URL": "https://fillwire.example.test?x=1"},
    ],
)
async def test_misconfigured_base_or_token_fails_closed_without_a_request(
    overrides: dict[str, object],
) -> None:
    await expect_reason(cfg(**overrides), "not_configured")


@pytest.mark.asyncio
async def test_success_parses_decimal_strings_utc_and_sends_bearer_once() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "bars": [
                    {
                        "time": "2026-11-24T06:30:00+09:00",
                        "open": "70100",
                        "high": "71000.5",
                        "low": "69900",
                        "close": "70800",
                        "volume": "12345",
                        "source": "KIS",
                        "venue": "KRX",
                    },
                    {"time": "2026-11-25T00:00:00Z", "close": "71000"},
                ]
            },
        )

    bars = await fetch(cfg(), handler)

    assert len(seen) == 1
    request = seen[0]
    assert request.headers["authorization"] == "Bearer tok-synthetic"
    assert request.url.path == fillwire.CHART_BARS_PATH
    assert request.url.params["market"] == "kr"
    assert request.url.params["symbol"] == "005930"
    assert request.url.params["tf"] == "1d"
    assert request.url.params["limit"] == "5"

    first, second = bars
    assert first.time == datetime(2026, 11, 23, 21, 30, tzinfo=UTC)
    assert first.time.tzinfo is UTC
    assert (first.open, first.high, first.low, first.close, first.volume) == (
        Decimal("70100"),
        Decimal("71000.5"),
        Decimal("69900"),
        Decimal("70800"),
        Decimal("12345"),
    )
    assert (first.source, first.venue) == ("KIS", "KRX")
    assert second.open is None and second.volume is None
    assert second.source is None and second.venue is None


@pytest.mark.asyncio
async def test_redirect_is_not_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/x"})

    await expect_reason(cfg(), "http_error", handler)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_non_200_is_http_error() -> None:
    await expect_reason(
        cfg(),
        "http_error",
        lambda request: httpx.Response(503, json={"bars": []}),
    )


@pytest.mark.asyncio
async def test_timeout_and_transport_failures_have_their_own_reasons() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    await expect_reason(cfg(), "timeout", timeout)
    await expect_reason(cfg(), "transport", refused)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"candles": []}',
        b'{"bars": "nope"}',
        b'{"bars": [{"time": "2026-11-25T00:00:00Z"}]}',
        b'{"bars": [{"time": "2026-11-25T00:00:00", "close": "1"}]}',
        b'{"bars": [{"time": "2026-11-25T00:00:00Z", "close": 71000}]}',
        b'{"bars": [{"time": "2026-11-25T00:00:00Z", "close": "NaN"}]}',
        b'{"bars": [{"time": "2026-11-25T00:00:00Z", "close": "1", "source": 7}]}',
        b'{"bars": ["x"]}',
    ],
)
async def test_malformed_body_is_bad_response(body: bytes) -> None:
    await expect_reason(
        cfg(),
        "bad_response",
        lambda request: httpx.Response(200, content=body),
    )


def test_unknown_reason_cannot_be_constructed() -> None:
    with pytest.raises(ValueError):
        fillwire.FillwireChartError("made_up")

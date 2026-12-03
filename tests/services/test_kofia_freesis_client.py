"""HTTP client contract for the FreeSIS endpoint (hk 8200); no network is used."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import httpx
import pytest

from app.services.kofia_freesis.client import (
    DATA_URL,
    KIND_BAD_SHAPE,
    KIND_BOT_DENIED,
    KIND_EMPTY_BODY,
    KIND_HTTP_STATUS,
    KIND_NOT_JSON,
    KIND_REDIRECT,
    KIND_TIMEOUT,
    KIND_TRANSPORT,
    MIN_REQUEST_INTERVAL_SECONDS,
    REFERER,
    FreesisClient,
    FreesisError,
    RequestPacer,
    build_request_body,
)
from app.services.kofia_freesis.series import MARKET_FUNDS, SECURITIES_LENDING

pytestmark = pytest.mark.unit

NOW = datetime(2030, 1, 5, 1, 0, tzinfo=UTC)
JSON_HEADERS = {"content-type": "application/json;charset=UTF-8"}
GOOD = json.dumps(
    {"unit": "", "ds1": [{"TMPV1": "20300104", "TMPV2": 1}], "dsmHeader": ""}
)


def _client(handler) -> tuple[FreesisClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = FreesisClient(
        transport=httpx.MockTransport(wrapped),
        pacer=RequestPacer(0.0),
        now=lambda: NOW,
    )
    return client, seen


@pytest.mark.asyncio
async def test_request_carries_the_documented_headers_and_body() -> None:
    client, seen = _client(
        lambda r: httpx.Response(200, headers=JSON_HEADERS, text=GOOD)
    )
    fetched = await client.fetch_window(
        MARKET_FUNDS, date(2030, 1, 1), date(2030, 1, 4)
    )
    await client.aclose()
    assert fetched.received_at == NOW
    assert fetched.payload["ds1"][0]["TMPV2"] == 1
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == DATA_URL
    assert request.headers["referer"] == REFERER
    assert "Chrome/" in request.headers["user-agent"]
    assert request.headers["content-type"] == "application/json; charset=UTF-8"
    assert json.loads(request.content) == {
        "dmSearch": {
            "OBJ_NM": "STATSCU0100000060BO",
            "tmpV1": "D",
            "tmpV45": "20300101",
            "tmpV46": "20300104",
            "tmpV40": "1",
        }
    }


def test_lending_request_sets_both_unit_divisors() -> None:
    body = build_request_body(SECURITIES_LENDING, date(2030, 1, 1), date(2030, 1, 2))
    assert body["dmSearch"]["OBJ_NM"] == "STATSCU0100000140BO"
    assert body["dmSearch"]["tmpV40"] == "1"
    assert body["dmSearch"]["tmpV41"] == "1"


@pytest.mark.asyncio
async def test_a_redirect_is_refused_and_never_followed() -> None:
    client, seen = _client(
        lambda r: httpx.Response(307, headers={"location": "/common/error.html"})
    )
    with pytest.raises(FreesisError) as caught:
        await client.fetch_window(MARKET_FUNDS, date(2030, 1, 1), date(2030, 1, 4))
    await client.aclose()
    assert caught.value.kind == KIND_REDIRECT
    assert caught.value.status_code == 307
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "kind", "status"),
    [
        (
            httpx.Response(
                200, headers={**JSON_HEADERS, "X-BotManager-Location": "https://x/deny"}
            ),
            KIND_BOT_DENIED,
            200,
        ),
        (httpx.Response(200, headers=JSON_HEADERS, content=b""), KIND_EMPTY_BODY, 200),
        (
            httpx.Response(200, headers={"content-type": "text/html"}, text="<html>"),
            KIND_NOT_JSON,
            200,
        ),
        (
            httpx.Response(200, headers=JSON_HEADERS, text='{"x": 1}'),
            KIND_BAD_SHAPE,
            200,
        ),
        (
            httpx.Response(200, headers=JSON_HEADERS, text="not json"),
            KIND_BAD_SHAPE,
            200,
        ),
        (httpx.Response(503, text="down"), KIND_HTTP_STATUS, 503),
    ],
)
async def test_bot_denial_and_odd_answers_are_closed_failures(
    response, kind, status
) -> None:
    client, seen = _client(lambda r: response)
    with pytest.raises(FreesisError) as caught:
        await client.fetch_window(MARKET_FUNDS, date(2030, 1, 1), date(2030, 1, 4))
    await client.aclose()
    assert (caught.value.kind, caught.value.status_code) == (kind, status)
    assert len(seen) == 1, "a denied request is not retried or varied"


@pytest.mark.asyncio
async def test_transport_and_timeout_errors_carry_only_a_kind() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret detail")

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret detail")

    for handler, kind in ((boom, KIND_TRANSPORT), (slow, KIND_TIMEOUT)):
        client, _ = _client(handler)
        with pytest.raises(FreesisError) as caught:
            await client.fetch_window(MARKET_FUNDS, date(2030, 1, 1), date(2030, 1, 4))
        await client.aclose()
        assert caught.value.kind == kind
        assert "secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_pacer_keeps_requests_at_least_the_interval_apart() -> None:
    assert MIN_REQUEST_INTERVAL_SECONDS >= 1.0
    now = [100.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    pacer = RequestPacer(1.1, clock=lambda: now[0], sleep=sleep)
    await pacer.wait()
    now[0] += 0.3
    await pacer.wait()
    await pacer.wait()
    assert slept == [pytest.approx(0.8), pytest.approx(1.1)]

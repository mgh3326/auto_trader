"""The POST that actually leaves the client, built by real httpx (hk 7302).

Unlike the fake in ``test_client_and_collector``, this runs httpx's own request
construction through ``httpx.MockTransport``: no socket opens, but the request is
encoded exactly as it would be on the wire. A ``data=`` list is refused here.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from urllib.parse import parse_qsl

import httpx
import pytest

from app.services.krx_short_daily.client import KrxShortClient
from app.services.krx_short_daily.spec import DATA_URL, REFERER_URL

pytestmark = pytest.mark.unit

SESSION = date(2026, 11, 27)
PAYLOAD = {"OutBlock_1": [], "CURRENT_DATETIME": "2026.11.28 AM 09:00:00"}


class WireHttp:
    """Hands the client real ``httpx.AsyncClient`` objects with a mock transport."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self._handler = handler

    def AsyncClient(self, **options: object) -> httpx.AsyncClient:  # noqa: N802 - httpx API
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handler), **options
        )


def _recording_handler(
    seen: list[httpx.Request],
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(
                200, headers={"content-type": "text/html"}, text="<html/>"
            )
        return httpx.Response(200, json=PAYLOAD)

    return handler


@pytest.mark.asyncio
async def test_the_post_body_is_urlencoded_with_repeated_keys_on_the_wire() -> None:
    seen: list[httpx.Request] = []
    async with KrxShortClient(http=WireHttp(_recording_handler(seen))) as client:
        body = await client.fetch_day("kospi", SESSION)

    assert body == PAYLOAD
    get_request, post = seen
    assert get_request.method == "GET" and str(get_request.url) == REFERER_URL
    assert post.method == "POST" and str(post.url) == DATA_URL
    assert (
        post.headers["content-type"]
        == "application/x-www-form-urlencoded; charset=UTF-8"
    )
    assert post.headers["referer"] == REFERER_URL

    pairs = parse_qsl(post.content.decode("utf-8"), keep_blank_values=True)
    assert [value for key, value in pairs if key == "secugrpId"] == [
        "STMFRTSCIFDRFS",
        "SRSW",
        "BC",
    ]
    assert ("trdDd", "20261127") in pairs
    assert ("mktId", "STK") in pairs
    assert ("bld", "dbms/MDC_OUT/STAT/srt/MDCSTAT30101_OUT") in pairs
    assert ("strtDd", "20261101") in pairs  # the first day of the session's month


@pytest.mark.asyncio
async def test_a_kosdaq_post_carries_the_ksq_market_id_on_the_wire() -> None:
    seen: list[httpx.Request] = []
    async with KrxShortClient(http=WireHttp(_recording_handler(seen))) as client:
        await client.fetch_day("kosdaq", SESSION)

    pairs = parse_qsl(seen[-1].content.decode("utf-8"), keep_blank_values=True)
    assert ("mktId", "KSQ") in pairs

"""Read-only KRX short-selling screen client (hk 7302).

Two exact URLs are reachable, both over https on the exact host, without redirects.
The check runs before any socket opens. The client performs the screen's own
sequence: a GET of the referer page to receive its session cookie, then one POST of
the block request. It never logs in and never answers a challenge.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services.krx_short_daily.errors import (
    KrxShortHostRefusedError,
    KrxShortMalformedError,
    KrxShortTransportError,
)
from app.services.krx_short_daily.spec import (
    ALLOWED_HOST,
    DATA_URL,
    REFERER_URL,
    USER_AGENT,
    form_fields,
)

TIMEOUT_SECONDS = 40.0
ALLOWED_URLS = frozenset({DATA_URL, REFERER_URL})


def assert_allowed_url(url: str) -> None:
    """Refuse any URL other than the two exact screen URLs, before a socket opens."""
    if url not in ALLOWED_URLS:
        raise KrxShortHostRefusedError()
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != ALLOWED_HOST:
        raise KrxShortHostRefusedError()
    if (
        parts.port is not None
        or parts.username is not None
        or parts.password is not None
    ):
        raise KrxShortHostRefusedError()


def _require_ok(response: Any) -> None:
    status = response.status_code
    if 300 <= status < 400:
        raise KrxShortTransportError("redirect_refused")
    if status != 200:
        raise KrxShortTransportError(f"http_{status}")


class KrxShortClient:
    """Fetches one market's block payload for one session date."""

    def __init__(self, *, http: Any = httpx) -> None:
        self._http = http

    async def fetch_day(self, market: str, session_date: date) -> dict[str, Any]:
        assert_allowed_url(REFERER_URL)
        assert_allowed_url(DATA_URL)
        form = form_fields(market, session_date)
        try:
            async with self._http.AsyncClient(
                timeout=httpx.Timeout(TIMEOUT_SECONDS),
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            ) as client:
                referer = await client.get(REFERER_URL)
                _require_ok(referer)
                response = await client.post(
                    DATA_URL, data=form, headers={"Referer": REFERER_URL}
                )
                _require_ok(response)
        except httpx.HTTPError as exc:
            raise KrxShortTransportError(type(exc).__name__) from None

        try:
            body = response.json()
        except ValueError:
            raise KrxShortMalformedError("json") from None
        if not isinstance(body, dict):
            raise KrxShortMalformedError("not_object")
        return body

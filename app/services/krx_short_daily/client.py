"""Read-only KRX short-selling screen client (hk 7302).

Two exact URLs are reachable, both over https on the exact host, without redirects.
The check runs before any socket opens. The client follows the screen's own
sequence: one GET of the referer page per run to receive its session cookie, then
one POST of the block request per market and date. It never logs in and never answers
a challenge. An optional ``pace`` callable is awaited before every network request
(the referer GET and each POST), so the minimum spacing covers every request.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any
from urllib.parse import urlencode, urlsplit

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
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=UTF-8"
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
    """Use as ``async with KrxShortClient() as client``; one session serves a whole run."""

    def __init__(
        self,
        *,
        http: Any = httpx,
        pace: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._http = http
        self._pace = pace
        self._client: Any = None
        self._referer_ready = False

    async def __aenter__(self) -> KrxShortClient:
        assert_allowed_url(REFERER_URL)
        assert_allowed_url(DATA_URL)
        self._client = self._http.AsyncClient(
            timeout=httpx.Timeout(TIMEOUT_SECONDS),
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> bool:
        client, self._client = self._client, None
        self._referer_ready = False
        if client is not None:
            await client.__aexit__(*exc)
        return False

    async def _pause(self) -> None:
        if self._pace is not None:
            await self._pace()

    async def _ensure_referer(self) -> None:
        """One referer GET per run; a failed GET is retried by the next fetch."""
        if self._referer_ready:
            return
        await self._pause()
        referer = await self._client.get(REFERER_URL)
        _require_ok(referer)
        self._referer_ready = True

    async def fetch_day(self, market: str, session_date: date) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError(
                "KrxShortClient must be used as an async context manager"
            )
        # The screen's form is a list of pairs: secugrpId repeats. httpx would treat a list
        # passed as ``data=`` as a raw synchronous stream, so the body is encoded here.
        body = urlencode(form_fields(market, session_date))
        try:
            await self._ensure_referer()
            await self._pause()
            response = await self._client.post(
                DATA_URL,
                content=body,
                headers={
                    "Referer": REFERER_URL,
                    "Content-Type": FORM_CONTENT_TYPE,
                },
            )
        except httpx.HTTPError as exc:
            raise KrxShortTransportError(type(exc).__name__) from None
        _require_ok(response)

        try:
            body = response.json()
        except ValueError:
            raise KrxShortMalformedError("json") from None
        if not isinstance(body, dict):
            raise KrxShortMalformedError("not_object")
        return body

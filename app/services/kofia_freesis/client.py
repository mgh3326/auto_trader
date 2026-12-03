"""Plain HTTP client for the FreeSIS row-data endpoint (hk 8200).

Client rule: ``httpx`` with a normal desktop Chrome ``User-Agent`` and the ``Referer`` the
site's own app sends, one JSON POST per window, no cookies, no JavaScript, redirects never
followed, requests at least ``MIN_REQUEST_INTERVAL_SECONDS`` apart. Anything the site
answers with a redirect, a BotManager header or an empty/non-JSON body is a closed
failure; this module never retries it differently or tries to get around it (no challenge
solving, no cookie harvesting, no TLS impersonation). Only the one fixed URL is reachable.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx

from app.services.kofia_freesis.parse import ResponseShapeError, decode_body
from app.services.kofia_freesis.series import SeriesSpec

DATA_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
REFERER = "https://freesis.kofia.or.kr/ui/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Content-Type": "application/json; charset=UTF-8",
    "Referer": REFERER,
    "Accept": "application/json, text/javascript, */*; q=0.01",
}
MIN_REQUEST_INTERVAL_SECONDS = 1.1
REQUEST_TIMEOUT_SECONDS = 60.0

KIND_REDIRECT = "redirect_refused"
KIND_BOT_DENIED = "bot_denied"
KIND_HTTP_STATUS = "http_status"
KIND_EMPTY_BODY = "empty_body"
KIND_NOT_JSON = "not_json"
KIND_BAD_SHAPE = "bad_shape"
KIND_TRANSPORT = "transport"
KIND_TIMEOUT = "timeout"


class FreesisError(RuntimeError):
    """A closed failure kind plus the HTTP status when there was one; no provider text."""

    def __init__(self, kind: str, *, status_code: int | None = None) -> None:
        super().__init__(kind if status_code is None else f"{kind}:{status_code}")
        self.kind = kind
        self.status_code = status_code


def utc_now() -> datetime:
    return datetime.now(UTC)


class RequestPacer:
    """Minimum gap between request starts; clock and sleep are injectable."""

    def __init__(
        self,
        interval_seconds: float = MIN_REQUEST_INTERVAL_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._interval = interval_seconds
        self._clock = clock
        self._sleep = sleep
        self._next_allowed = 0.0

    async def wait(self) -> None:
        now = self._clock()
        if now < self._next_allowed:
            await self._sleep(self._next_allowed - now)
            now = self._clock()
        self._next_allowed = now + self._interval


@dataclass(frozen=True)
class FetchedWindow:
    payload: dict[str, Any]
    received_at: datetime
    status_code: int
    byte_count: int


def build_request_body(spec: SeriesSpec, start: date, end: date) -> dict[str, Any]:
    return {
        "dmSearch": {
            "OBJ_NM": spec.obj_nm,
            "tmpV1": "D",
            "tmpV45": start.strftime("%Y%m%d"),
            "tmpV46": end.strftime("%Y%m%d"),
            **spec.request_params,
        }
    }


class FreesisClient:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        pacer: RequestPacer | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
            trust_env=False,
        )
        self._pacer = pacer or RequestPacer()
        self._now = now

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch_window(
        self, spec: SeriesSpec, start: date, end: date
    ) -> FetchedWindow:
        body = json.dumps(build_request_body(spec, start, end)).encode("utf-8")
        await self._pacer.wait()
        try:
            response = await self._client.post(
                DATA_URL, content=body, headers=REQUEST_HEADERS
            )
        except httpx.TimeoutException as exc:
            raise FreesisError(KIND_TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise FreesisError(KIND_TRANSPORT) from exc
        received_at = self._now()
        status = response.status_code
        if 300 <= status < 400:
            raise FreesisError(KIND_REDIRECT, status_code=status)
        if "x-botmanager-location" in response.headers:
            raise FreesisError(KIND_BOT_DENIED, status_code=status)
        if status != 200:
            raise FreesisError(KIND_HTTP_STATUS, status_code=status)
        if not response.content:
            raise FreesisError(KIND_EMPTY_BODY, status_code=status)
        if "json" not in response.headers.get("content-type", "").lower():
            raise FreesisError(KIND_NOT_JSON, status_code=status)
        try:
            payload = decode_body(response.content)
        except ResponseShapeError as exc:
            raise FreesisError(KIND_BAD_SHAPE, status_code=status) from exc
        return FetchedWindow(
            payload=payload,
            received_at=received_at,
            status_code=status,
            byte_count=len(response.content),
        )

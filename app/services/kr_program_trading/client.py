"""Paced, unauthenticated Naver client for KR program-trading flows (hk 8035).

The endpoint is the same public JSON the Naver stock pages read without a login:
``/api/domestic/market/trendProgram``. Only that host and path are reachable; redirects
are refused; every response must be ``application/json``. A failed request raises
``ProgramFetchError`` and is never turned into empty data.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

ALLOWED_HOST = "stock.naver.com"
PROGRAM_PATH = "/api/domestic/market/trendProgram"
PROGRAM_URL = f"https://{ALLOWED_HOST}{PROGRAM_PATH}"
ALLOWED_TRADE_TYPES = frozenset({"KRX", "NXT"})
ALLOWED_MARKETS = frozenset({"KOSPI", "KOSDAQ"})
ALLOWED_PERIODS = frozenset({"DATE", "TIME"})
PAGE_SIZE = 30
MIN_INTERVAL_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 15.0
USER_AGENT = "auto-trader-kr-program-trading/1.0"


class ProgramFetchError(RuntimeError):
    """A source-specific failure; failed responses must never become empty data."""


class NaverProgramClient:
    def __init__(
        self,
        *,
        http: Any = httpx,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    async def _pace(self) -> None:
        if self._last_request is None:
            return
        delay = MIN_INTERVAL_SECONDS - (self._clock() - self._last_request)
        if delay > 0:
            await self._sleep(delay)

    async def fetch_page(
        self,
        *,
        trade_type: str,
        market: str,
        bizdate: str,
        period_type: str,
        start_idx: int,
    ) -> dict[str, Any]:
        """Fetch one page of trendProgram; the query is built from validated fields only."""
        if trade_type not in ALLOWED_TRADE_TYPES:
            raise ProgramFetchError("unsupported tradeType")
        if market not in ALLOWED_MARKETS:
            raise ProgramFetchError("unsupported krxMarketType")
        if period_type not in ALLOWED_PERIODS:
            raise ProgramFetchError("unsupported periodType")
        if (
            len(bizdate) != 8
            or not bizdate.isdigit()
            or start_idx < 0
            or start_idx % PAGE_SIZE != 0
        ):
            raise ProgramFetchError("invalid bizdate or startIdx")
        if urlsplit(PROGRAM_URL).hostname != ALLOWED_HOST:
            raise ProgramFetchError("Naver host is not allowlisted")
        params = {
            "tradeType": trade_type,
            "krxMarketType": market,
            "bizdate": bizdate,
            "startIdx": str(start_idx),
            "pageSize": str(PAGE_SIZE),
            "periodType": period_type,
        }
        await self._pace()
        try:
            async with self._http.AsyncClient(
                timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS),
                follow_redirects=False,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            ) as client:
                self._last_request = self._clock()
                response = await client.get(PROGRAM_URL, params=params)
                response.raise_for_status()
                content_type = (
                    response.headers.get("content-type", "").split(";", 1)[0].strip()
                )
                if content_type.lower() != "application/json":
                    raise ProgramFetchError("Naver response is not application/json")
                payload = response.json()
        except ProgramFetchError:
            raise
        except Exception as exc:
            raise ProgramFetchError(
                f"Naver program request failed: {type(exc).__name__}"
            ) from exc
        if not isinstance(payload, dict):
            raise ProgramFetchError("Naver program payload must be an object")
        return payload

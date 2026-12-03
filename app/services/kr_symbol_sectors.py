"""Complete Naver KR industry membership reader for symbol sector sync."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.symbol import KR_SHORT_CODE

HOST = "m.stock.naver.com"
ALLOWED_HOSTS = frozenset({HOST})
BASE_URL = f"https://{HOST}/api/stocks/industry"
PAGE_SIZE = 100
REQUEST_INTERVAL_SECONDS = 0.5


class KRSectorFetchError(RuntimeError):
    """Naver industry data could not be read as a complete snapshot."""


@dataclass(frozen=True, slots=True)
class Industry:
    no: int
    name: str
    total_count: int


def _object(value: object, *, description: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{description} must be an object")
    return value


def _rows(payload: object, key: str, *, description: str) -> list[Mapping[str, Any]]:
    value = _object(payload, description=description).get(key)
    if not isinstance(value, list) or any(
        not isinstance(row, Mapping) for row in value
    ):
        raise ValueError(f"{description} must contain a {key} list of objects")
    return value


def parse_industry_list(payload: object) -> tuple[int, list[Industry]]:
    """Parse Naver's ``groups`` page and its declared full industry count."""
    data = _object(payload, description="industry list")
    total = data.get("totalCount")
    if type(total) is not int or total < 0:
        raise ValueError("industry totalCount must be a nonnegative integer")
    groups = _rows(data, "groups", description="industry list")
    result: list[Industry] = []
    for row in groups:
        no, name, total_count = row.get("no"), row.get("name"), row.get("totalCount")
        if type(no) is not int or no < 0:
            raise ValueError("industry no must be a nonnegative integer")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise ValueError("industry name must be a nonempty bounded string")
        if type(total_count) is not int or total_count < 0:
            raise ValueError("industry member totalCount must be nonnegative")
        result.append(Industry(no=no, name=name.strip(), total_count=total_count))
    return total, result


def parse_industry_members(payload: object) -> tuple[int, list[str]]:
    """Parse one Naver industry page, rejecting invalid or repeated codes later."""
    data = _object(payload, description="industry members")
    total = data.get("totalCount")
    if type(total) is not int or total < 0:
        raise ValueError("member totalCount must be a nonnegative integer")
    stocks = _rows(data, "stocks", description="industry members")
    symbols: list[str] = []
    for row in stocks:
        symbol = row.get("itemCode")
        if not isinstance(symbol, str) or KR_SHORT_CODE.fullmatch(symbol) is None:
            raise ValueError("industry itemCode must be a six-character KR short code")
        stock_end_type = row.get("stockEndType")
        if not isinstance(stock_end_type, str) or not stock_end_type.strip():
            raise ValueError("industry member stockEndType must be a nonempty string")
        symbols.append(symbol)
    return total, symbols


class NaverKRSectorClient:
    """Paced, no-redirect reader that returns only a complete industry map."""

    def __init__(
        self,
        *,
        http: Any = httpx,
        sleep: Any = asyncio.sleep,
        monotonic: Any = time.monotonic,
    ) -> None:
        self._http = http
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: float | None = None
        self._request_lock = asyncio.Lock()

    async def _get_json(self, url: str, params: dict[str, str]) -> object:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ALLOWED_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            raise KRSectorFetchError("Naver URL is not allowlisted")
        async with self._request_lock:
            if self._last_request is not None:
                delay = REQUEST_INTERVAL_SECONDS - (
                    self._monotonic() - self._last_request
                )
                if delay > 0:
                    await self._sleep(delay)
            try:
                async with self._http.AsyncClient(
                    timeout=httpx.Timeout(15.0),
                    follow_redirects=False,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "auto-trader-kr-symbol-sectors/1.0",
                    },
                ) as client:
                    self._last_request = self._monotonic()
                    response = await client.get(url, params=params)
                    response.raise_for_status()
                    if (
                        response.headers.get("content-type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                        != "application/json"
                    ):
                        raise KRSectorFetchError(
                            "Naver response content type is not application/json"
                        )
                    return response.json()
            except KRSectorFetchError:
                raise
            except Exception as exc:
                raise KRSectorFetchError(
                    f"Naver request failed: {type(exc).__name__}"
                ) from exc

    async def fetch_industries(self) -> list[Industry]:
        industries: list[Industry] = []
        expected_total: int | None = None
        page = 1
        try:
            while True:
                payload = await self._get_json(
                    BASE_URL,
                    {"page": str(page), "pageSize": str(PAGE_SIZE)},
                )
                page_total, rows = parse_industry_list(payload)
                if expected_total is None:
                    expected_total = page_total
                elif page_total != expected_total:
                    raise ValueError("industry totalCount changed while paging")
                industries.extend(rows)
                if len(industries) > expected_total:
                    raise ValueError("industry pages exceed declared totalCount")
                # The list endpoint returns 404 after its last full result page. Its
                # declared total is the terminal marker; membership endpoints return
                # a successful empty page and are read through that page below.
                if not rows or len(industries) == expected_total:
                    break
                page += 1
            if expected_total is None or len(industries) != expected_total:
                raise ValueError("industry list ended before declared totalCount")
            if len({item.no for item in industries}) != len(industries):
                raise ValueError("industry list contains duplicate numbers")
            if len({item.name for item in industries}) != len(industries):
                raise ValueError("industry list contains duplicate names")
            return industries
        except Exception as exc:
            if isinstance(exc, KRSectorFetchError):
                raise
            raise KRSectorFetchError(
                f"Naver industry list invalid: {type(exc).__name__}"
            ) from exc

    async def fetch_sector_map(self) -> tuple[list[Industry], dict[str, Industry]]:
        """Read every industry page through an empty page; partial maps never escape."""
        industries = await self.fetch_industries()
        mapping: dict[str, Industry] = {}
        try:
            for industry in industries:
                page = 1
                expected_total: int | None = None
                member_count = 0
                seen_in_industry: set[str] = set()
                while True:
                    payload = await self._get_json(
                        f"{BASE_URL}/{industry.no}",
                        {"page": str(page), "pageSize": str(PAGE_SIZE)},
                    )
                    page_total, symbols = parse_industry_members(payload)
                    if expected_total is None:
                        expected_total = page_total
                        if expected_total != industry.total_count:
                            raise ValueError("industry member count changed from list")
                    elif page_total != expected_total:
                        raise ValueError(
                            "industry member totalCount changed while paging"
                        )
                    if not symbols:
                        break
                    for symbol in symbols:
                        if symbol in seen_in_industry:
                            raise ValueError("industry contains duplicate itemCode")
                        if symbol in mapping:
                            raise ValueError("symbol appears in multiple industries")
                        seen_in_industry.add(symbol)
                        mapping[symbol] = industry
                    member_count += len(symbols)
                    page += 1
                if expected_total is None or member_count != expected_total:
                    raise ValueError(
                        "industry member pages ended before declared totalCount"
                    )
            return industries, mapping
        except Exception as exc:
            if isinstance(exc, KRSectorFetchError):
                raise
            raise KRSectorFetchError(
                f"Naver industry members invalid: {type(exc).__name__}"
            ) from exc

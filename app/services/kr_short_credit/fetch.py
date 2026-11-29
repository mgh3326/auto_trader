"""Paged, paced Toss trend fetches for one symbol (hk 7288).

Pacing keeps this collector at about 4 requests/second against the shared
STOCK_TRADING_TREND group (10/s), so it never takes more than half of it.
A page the provider cannot finish is a failure or a truncation for the whole
symbol; nothing partial is reported as complete and nothing is zero-filled.
Errors are recorded by exception class name only, never by provider text.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Protocol

from app.services.brokers.toss.dto import TossTradingTrendPage

PAGE_COUNT = 100
TREND_REQUEST_INTERVAL_SECONDS = (
    0.25  # <= 4 requests/s, i.e. under half of the 10/s group
)
ENDPOINTS = ("short_selling", "securities_lending", "credit_trades")

STATUS_OK = "ok"
STATUS_TRUNCATED = "truncated"
STATUS_FAILED = "failed"


class TrendPaginationError(RuntimeError):
    """The provider's ``nextUntil`` did not move backwards; the symbol is not trusted."""


class TrendReadView(Protocol):
    async def short_selling(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage: ...

    async def securities_lending(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage: ...

    async def credit_trades(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage: ...


class RequestPacer:
    """Enforces a minimum gap between request starts; clock and sleep are injectable."""

    def __init__(
        self,
        interval_seconds: float = TREND_REQUEST_INTERVAL_SECONDS,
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
class EndpointFetch:
    endpoint: str
    pages: int
    records: tuple[dict[str, Any], ...]
    received_at: datetime
    history_complete: bool  # True when the provider reported no further ``nextUntil``


@dataclass(frozen=True)
class SymbolFetch:
    symbol: str
    status: str
    error_class: str | None = None
    endpoints: dict[str, EndpointFetch] = field(default_factory=dict)
    truncated_endpoints: tuple[str, ...] = ()

    @property
    def writable(self) -> bool:
        return self.status == STATUS_OK


def utc_now() -> datetime:
    return datetime.now(UTC)


async def _fetch_endpoint(
    *,
    endpoint: str,
    call: Callable[..., Awaitable[TossTradingTrendPage]],
    symbol: str,
    pacer: RequestPacer,
    count: int,
    max_pages: int,
    now: Callable[[], datetime],
) -> EndpointFetch | str:
    """Return the endpoint's fetch, or the endpoint name when the page cap truncates it."""
    cursor: date | None = None
    records: list[dict[str, Any]] = []
    received_at: datetime | None = None
    pages = 0
    for _ in range(max_pages):
        await pacer.wait()
        page = await call(symbol, count=count, until=cursor)
        if received_at is None:
            received_at = now()
        pages += 1
        records.extend(page.records)
        if page.next_until is None:
            # Only an absent nextUntil means the provider has no older history.
            return EndpointFetch(
                endpoint=endpoint,
                pages=pages,
                records=tuple(records),
                received_at=received_at,
                history_complete=True,
            )
        # Checked on every page that carries a cursor, including an empty one.
        if cursor is not None and page.next_until >= cursor:
            raise TrendPaginationError(f"{endpoint}: nextUntil did not move backwards")
        cursor = page.next_until
    if max_pages == 1:
        # Latest-page mode: the provider has more history, but this run only takes the page.
        return EndpointFetch(
            endpoint=endpoint,
            pages=pages,
            records=tuple(records),
            received_at=received_at or now(),
            history_complete=False,
        )
    return endpoint  # backfill cap reached while history remains: truncated


async def fetch_symbol(
    view: TrendReadView,
    symbol: str,
    *,
    pacer: RequestPacer,
    count: int = PAGE_COUNT,
    max_pages: int = 1,
    now: Callable[[], datetime] = utc_now,
) -> SymbolFetch:
    """Fetch all three trend endpoints for one symbol, all-or-nothing per endpoint."""
    calls: dict[str, Callable[..., Awaitable[TossTradingTrendPage]]] = {
        "short_selling": view.short_selling,
        "securities_lending": view.securities_lending,
        "credit_trades": view.credit_trades,
    }
    fetched: dict[str, EndpointFetch] = {}
    truncated: list[str] = []
    try:
        for endpoint in ENDPOINTS:
            outcome = await _fetch_endpoint(
                endpoint=endpoint,
                call=calls[endpoint],
                symbol=symbol,
                pacer=pacer,
                count=count,
                max_pages=max_pages,
                now=now,
            )
            if isinstance(outcome, str):
                truncated.append(outcome)
            else:
                fetched[endpoint] = outcome
    except Exception as exc:  # CancelledError is a BaseException and propagates.
        return SymbolFetch(
            symbol=symbol, status=STATUS_FAILED, error_class=type(exc).__name__
        )
    if truncated:
        return SymbolFetch(
            symbol=symbol,
            status=STATUS_TRUNCATED,
            truncated_endpoints=tuple(truncated),
        )
    return SymbolFetch(symbol=symbol, status=STATUS_OK, endpoints=fetched)

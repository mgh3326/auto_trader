"""Stored-first, fetch-once resolution of one market-context part (hk 8849).

A part is answered from storage when storage holds a value that was *known at*
``as_of`` (its event time and its first receipt are both <= ``as_of``) and is fresh for
that time. Otherwise the existing collector/writer is called once, the result is stored,
and the part is read again. A value whose first receipt is later than ``as_of`` is never
presented as known at ``as_of``: it is returned with ``backfilled=True``.

Statuses: ok | fetched | backfilled | not_available | unsupported.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from app.schemas.research_market_context import MarketContextPart

# The closed reason vocabulary of a not_available / unsupported part.
REASONS = (
    "read_failed",
    "provider_error",
    "rate_limited",
    "deadline_exceeded",
    "no_data_at_as_of",
    "calendar_unavailable",
    "symbol_not_supported",
    "market_not_supported",
)


class BudgetExceeded(Exception):
    """The provider's request budget cannot be had before the request deadline."""


class ProviderFetchError(Exception):
    """The provider answered, but the collector could not use the answer.

    ``error_class`` is what the collector reported (a class name, never provider text).
    """

    def __init__(self, error_class: str = "ProviderFetchError") -> None:
        super().__init__(error_class)
        self.error_class = error_class


class CalendarUnavailable(Exception):
    """The exchange calendar could not classify the date; never guess a session."""


class ProviderLimiter:
    """One shared pacing budget per provider; waits, never retries.

    ``acquire`` reserves ``cost`` request slots spaced ``min_interval`` apart and sleeps
    until the first slot. If that slot lies beyond ``deadline`` (a monotonic timestamp) the
    reservation is refused and nothing is consumed.
    """

    def __init__(
        self,
        min_interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._next_free = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self, deadline: float, cost: int = 1) -> None:
        async with self._lock:
            start = max(self._clock(), self._next_free)
            if start > deadline:
                raise BudgetExceeded
            self._next_free = start + max(1, cost) * self._interval
        delay = start - self._clock()
        if delay > 0:
            await self._sleep(delay)


# Provider pacing in seconds between requests. The collectors keep their own pacing; this
# is the cross-request budget shared by every concurrent caller of the same provider.
_PROVIDER_INTERVALS = {"binance_usdm": 0.25, "naver": 1.0, "toss": 0.25}
_LIMITERS: dict[str, ProviderLimiter] = {}


def provider_limiter(provider: str) -> ProviderLimiter:
    limiter = _LIMITERS.get(provider)
    if limiter is None:
        limiter = _LIMITERS[provider] = ProviderLimiter(_PROVIDER_INTERVALS[provider])
    return limiter


@dataclass(frozen=True)
class Observation:
    """One stored value.

    ``event_time`` is what the provider says the value describes; ``known_at`` is when we
    first received it (for a row that can be rewritten: when it was last written).
    ``key_date`` is the trading date the value belongs to, when it has one.
    """

    event_time: datetime
    known_at: datetime
    data: dict[str, Any]
    key_date: date | None = None


ReadFn = Callable[[datetime], Awaitable[list[Observation]]]
FetchFn = Callable[[datetime, Callable[[], None]], Awaitable[None]]
FreshFn = Callable[[Sequence[Observation], datetime], bool]


@dataclass(frozen=True)
class PartSpec:
    name: str
    source: str | list[str]
    provider: str
    fetch_cost: int
    read: ReadFn
    fetch: FetchFn
    is_fresh: FreshFn
    max_items: int = 4


@dataclass
class _Calls:
    count: int = 0

    def on_send(self) -> None:
        self.count += 1


def unsupported_part(reason: str, source: str | list[str] | None = None):
    return MarketContextPart(status="unsupported", reason=reason, source=source)


def _item(obs: Observation, *, backfilled: bool) -> dict[str, Any]:
    return {
        **obs.data,
        "event_time": obs.event_time.isoformat(),
        "known_at": obs.known_at.isoformat(),
        "backfilled": backfilled,
    }


def _top(observations: Sequence[Observation], limit: int) -> list[Observation]:
    return sorted(observations, key=lambda o: o.event_time, reverse=True)[:limit]


def _classify(
    rows: Sequence[Observation], as_of: datetime, spec: PartSpec
) -> tuple[str, list[Observation]] | None:
    """('ok' | 'backfilled', items) when storage answers for ``as_of``, else None."""
    known = [r for r in rows if r.known_at <= as_of]
    if known and spec.is_fresh(known, as_of):
        return "ok", _top(known, spec.max_items)
    late = [r for r in rows if r.known_at > as_of]
    if late and spec.is_fresh(late, as_of):
        return "backfilled", _top(late, spec.max_items)
    return None


def _part(
    spec: PartSpec,
    status: str,
    items: Sequence[Observation] = (),
    *,
    calls: int,
    reason: str | None = None,
    error_class: str | None = None,
) -> MarketContextPart:
    backfilled = status == "backfilled"
    return MarketContextPart(
        status=status,  # type: ignore[arg-type]
        reason=reason,
        error_class=error_class,
        backfilled=backfilled,
        source=spec.source,
        basis_time=max((o.event_time for o in items), default=None),
        items=[_item(o, backfilled=backfilled) for o in items],
        provider_calls=calls,
    )


async def resolve_part(
    spec: PartSpec,
    *,
    as_of: datetime,
    live: bool,
    deadline: float,
    now: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
) -> MarketContextPart:
    """Answer one part; never raises (a part failure must not fail the response)."""
    calls = _Calls()
    try:
        return await _resolve(spec, as_of, live, deadline, now, monotonic, calls)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # last-resort boundary: expose the class only
        return _part(
            spec,
            "not_available",
            calls=calls.count,
            reason="read_failed",
            error_class=type(exc).__name__,
        )


def _calendar_unavailable(spec: PartSpec, calls: _Calls) -> MarketContextPart:
    return _part(
        spec,
        "not_available",
        calls=calls.count,
        reason="calendar_unavailable",
        error_class="CalendarUnavailable",
    )


async def _resolve(
    spec: PartSpec,
    as_of: datetime,
    live: bool,
    deadline: float,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    calls: _Calls,
) -> MarketContextPart:
    try:
        rows = await spec.read(as_of)
        stored = _classify(rows, as_of, spec)
    except CalendarUnavailable:
        return _calendar_unavailable(spec, calls)
    except Exception as exc:
        return _part(
            spec,
            "not_available",
            calls=calls.count,
            reason="read_failed",
            error_class=type(exc).__name__,
        )
    if stored is not None:
        status, items = stored
        return _part(spec, status, items, calls=calls.count)

    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            await provider_limiter(spec.provider).acquire(deadline, spec.fetch_cost)
            await spec.fetch(as_of, calls.on_send)
    except BudgetExceeded:
        return _part(spec, "not_available", calls=calls.count, reason="rate_limited")
    except TimeoutError:
        return _part(
            spec, "not_available", calls=calls.count, reason="deadline_exceeded"
        )
    except CalendarUnavailable:
        return _calendar_unavailable(spec, calls)
    except Exception as exc:
        return _part(
            spec,
            "not_available",
            calls=calls.count,
            reason="provider_error",
            error_class=getattr(exc, "error_class", None) or type(exc).__name__,
        )

    # A live read counts what the fetch just stored as known: its receipt is "now".
    effective = max(as_of, now()) if live else as_of
    try:
        rows = await spec.read(effective)
        stored = _classify(rows, effective, spec)
    except CalendarUnavailable:
        return _calendar_unavailable(spec, calls)
    except Exception as exc:
        return _part(
            spec,
            "not_available",
            calls=calls.count,
            reason="read_failed",
            error_class=type(exc).__name__,
        )
    if stored is None:
        return _part(
            spec, "not_available", calls=calls.count, reason="no_data_at_as_of"
        )
    status, items = stored
    return _part(
        spec, "fetched" if status == "ok" else status, items, calls=calls.count
    )

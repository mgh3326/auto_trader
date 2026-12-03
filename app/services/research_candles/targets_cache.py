"""hk 8216: in-process cache for the research-minutes ``targets`` read.

``build_targets`` takes tens of seconds (holdings reads, screener snapshot and
pick-log reads), far above the fillwire KR minute writer's client timeout. This
module keeps the last computed payload per market and answers from it:

* a cached payload younger than ``ttl_seconds`` is served without any work;
* an older payload is served at once while one background recompute runs
  (stale-while-revalidate), so a caller never waits behind a recompute;
* concurrent callers share one computation (single-flight);
* with no payload yet, callers wait for the first computation, and a failure
  is raised to them exactly as before this cache existed;
* a failed recompute keeps the last good payload and records the failure class
  as ``stale_reason``. Recompute attempts are spaced ``ttl_seconds`` apart
  whether they succeed or fail, so a failing builder is not hammered.

The clock is injected so tests drive time without sleeping. The cache never
reads the database or the broker itself: the caller passes the computation.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

TARGETS_TTL_SECONDS = 60
_MAX_REASON_CHARS = 120

Clock = Callable[[], datetime]
Compute = Callable[[], Awaitable[dict[str, Any]]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class _Entry:
    market: str
    payload: dict[str, Any] | None = None
    computed_at: datetime | None = None
    stale_reason: str | None = None
    next_attempt_at: datetime | None = None
    inflight: asyncio.Task[dict[str, Any]] | None = None


def _consume(task: asyncio.Task[dict[str, Any]]) -> None:
    # A background recompute nobody awaits still has its exception retrieved, so
    # the event loop does not report it as never retrieved.
    if not task.cancelled():
        task.exception()


class TargetsCache:
    """Per-market last-good payload with single-flight recompute."""

    def __init__(
        self,
        *,
        clock: Clock = _utc_now,
        ttl_seconds: int = TARGETS_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._ttl = timedelta(seconds=ttl_seconds)
        self._entries: dict[str, _Entry] = {}

    def _entry(self, market: str) -> _Entry:
        entry = self._entries.get(market)
        if entry is None:
            entry = _Entry(market=market)
            self._entries[market] = entry
        return entry

    async def get(self, market: str, compute: Compute) -> dict[str, Any]:
        """Return the market's payload, with ``computed_at`` and ``age_seconds``."""
        entry = self._entry(market)
        now = self._clock()
        if entry.payload is None:
            # No good payload ever: behave as before the cache. Concurrent
            # callers share one computation; a failure reaches every waiter.
            task = entry.inflight or self._start(entry, compute)
            await asyncio.shield(task)
            return self._render(entry, self._clock())
        if not self._is_fresh(entry, now) and self._due(entry, now):
            if entry.inflight is None:
                self._start(entry, compute)
        return self._render(entry, now)

    def _is_fresh(self, entry: _Entry, now: datetime) -> bool:
        return entry.computed_at is not None and now - entry.computed_at < self._ttl

    def _due(self, entry: _Entry, now: datetime) -> bool:
        return entry.next_attempt_at is None or now >= entry.next_attempt_at

    def _start(self, entry: _Entry, compute: Compute) -> asyncio.Task[dict[str, Any]]:
        task = asyncio.create_task(self._recompute(entry, compute))
        entry.inflight = task
        task.add_done_callback(_consume)
        return task

    async def _recompute(self, entry: _Entry, compute: Compute) -> dict[str, Any]:
        try:
            payload = await compute()
        except Exception as exc:
            entry.next_attempt_at = self._clock() + self._ttl
            if entry.payload is not None:
                reason = (type(exc).__name__ or "Error")[:_MAX_REASON_CHARS]
                entry.stale_reason = reason
                logger.warning(
                    "research minute targets recompute failed market=%s error=%s; "
                    "serving the last good payload",
                    entry.market,
                    reason,
                )
            raise
        else:
            computed_at = self._clock()
            entry.payload = payload
            entry.computed_at = computed_at
            entry.stale_reason = None
            entry.next_attempt_at = computed_at + self._ttl
            return payload
        finally:
            entry.inflight = None

    def _render(self, entry: _Entry, now: datetime) -> dict[str, Any]:
        assert entry.payload is not None and entry.computed_at is not None
        out = dict(entry.payload)
        age = (now - entry.computed_at).total_seconds()
        out["computed_at"] = entry.computed_at.isoformat()
        out["age_seconds"] = round(max(age, 0.0), 3)
        if entry.stale_reason is not None:
            out["stale_reason"] = entry.stale_reason
        return out


__all__ = ["TARGETS_TTL_SECONDS", "TargetsCache"]

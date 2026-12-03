"""hk 8216: the research-minutes ``targets`` read answers from a cache.

Four behaviours, with a fake slow builder and an injected clock (no sleeps):
a call within the TTL does not recompute and does not await the builder;
concurrent callers share one computation; a stale payload is served at once
while one background recompute runs; a failed recompute keeps the last good
payload with ``stale_reason`` and is not retried for another TTL. The route
test checks that the HTTP answer carries ``computed_at`` and ``age_seconds``
and that the existing keys are unchanged.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import research_minutes_ingest as router_mod
from app.routers.research_minutes_ingest import router as ingest_router
from app.services.research_candles import minute_ingest as mi
from app.services.research_candles.targets_cache import TargetsCache

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_TARGETS_PATH = "/trading/api/research-minutes/targets"
_HEADER = "X-Research-Minutes-Ingest-Token"
_TOKEN = "minutes-secret"
_START = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)


class _Clock:
    def __init__(self) -> None:
        self.now = _START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _Builder:
    """A slow fake of ``build_targets_payload``; each call yields a new symbol."""

    def __init__(self) -> None:
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.fail_next: Exception | None = None

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        return {"market": "kr", "symbols": [f"S{self.calls}"], "errors": []}


async def _settle(cache: TargetsCache, market: str = "kr") -> None:
    """Let the background recompute finish (it is detached from the caller)."""
    entry = cache._entries[market]
    for _ in range(100):
        if entry.inflight is None:
            return
        await asyncio.sleep(0)
    raise AssertionError("background recompute did not finish")


async def test_research_minutes_call_within_ttl_does_not_recompute_or_await() -> None:
    clock = _Clock()
    cache = TargetsCache(clock=clock)
    builder = _Builder()
    first = await cache.get("kr", builder)

    builder.gate = asyncio.Event()  # a builder that would block forever
    clock.advance(59)
    second = await asyncio.wait_for(cache.get("kr", builder), timeout=1)

    assert builder.calls == 1
    assert second["symbols"] == first["symbols"]
    assert second["age_seconds"] == 59.0


async def test_research_minutes_concurrent_callers_share_one_computation() -> None:
    cache = TargetsCache(clock=_Clock())
    builder = _Builder()
    builder.gate = asyncio.Event()

    callers = [asyncio.create_task(cache.get("kr", builder)) for _ in range(5)]
    for _ in range(5):
        await asyncio.sleep(0)  # every caller is now waiting on the one task
    builder.gate.set()
    payloads = await asyncio.gather(*callers)

    assert builder.calls == 1
    assert {tuple(p["symbols"]) for p in payloads} == {("S1",)}


async def test_research_minutes_stale_payload_is_served_while_recomputing() -> None:
    clock = _Clock()
    cache = TargetsCache(clock=clock)
    builder = _Builder()
    await cache.get("kr", builder)  # S1 computed at START

    clock.advance(61)
    builder.gate = asyncio.Event()  # the recompute will block until released
    previous = await asyncio.wait_for(cache.get("kr", builder), timeout=1)
    assert previous["symbols"] == ["S1"]
    assert previous["age_seconds"] == 61.0
    await asyncio.sleep(0)  # the detached recompute starts on the next turn
    assert builder.calls == 2  # one background recompute started

    builder.gate.set()
    await _settle(cache)
    fresh = await cache.get("kr", builder)
    assert fresh["symbols"] == ["S2"]
    assert fresh["age_seconds"] == 0.0
    assert builder.calls == 2


async def test_research_minutes_failed_recompute_keeps_last_good_payload() -> None:
    clock = _Clock()
    cache = TargetsCache(clock=clock)
    builder = _Builder()
    await cache.get("kr", builder)  # S1

    clock.advance(61)
    builder.fail_next = RuntimeError("builder down")
    served = await cache.get("kr", builder)  # starts the failing recompute
    await _settle(cache)
    assert served["symbols"] == ["S1"]
    assert builder.calls == 2

    # The failure is reported on the payload that is still served.
    kept = await cache.get("kr", builder)
    assert kept["symbols"] == ["S1"]
    assert kept["stale_reason"] == "RuntimeError"
    assert builder.calls == 2  # not retried inside the next TTL

    clock.advance(30)
    await cache.get("kr", builder)
    assert builder.calls == 2

    clock.advance(30)  # 60 s after the failed attempt: one more try
    await cache.get("kr", builder)
    await _settle(cache)
    recovered = await cache.get("kr", builder)
    assert recovered["symbols"] == ["S3"]
    assert "stale_reason" not in recovered
    assert builder.calls == 3


async def test_research_minutes_first_computation_failure_reaches_the_caller() -> None:
    cache = TargetsCache(clock=_Clock())
    builder = _Builder()
    builder.fail_next = RuntimeError("no payload yet")

    with pytest.raises(RuntimeError, match="no payload yet"):
        await cache.get("kr", builder)

    # With no good payload ever, the next call computes again, as before.
    answer = await cache.get("kr", builder)
    assert answer["symbols"] == ["S2"]
    assert builder.calls == 2


async def test_research_minutes_payload_gains_computed_at_and_age() -> None:
    clock = _Clock()
    cache = TargetsCache(clock=clock)
    builder = _Builder()
    await cache.get("kr", builder)
    clock.advance(12.5)
    payload = await cache.get("kr", builder)

    assert payload["computed_at"] == _START.isoformat()
    assert datetime.fromisoformat(payload["computed_at"]).utcoffset() == timedelta(0)
    assert payload["age_seconds"] == 12.5
    assert payload["symbols"] == ["S1"]
    assert "stale_reason" not in payload


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(ingest_router)
    app.add_middleware(AuthMiddleware)
    app.dependency_overrides[get_db] = lambda: object()
    return app


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_TOKEN", _TOKEN, raising=False
    )
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", _HEADER, raising=False
    )


async def test_research_minutes_route_answers_with_computed_at_and_age(
    monkeypatch: pytest.MonkeyPatch, armed: None
) -> None:
    clock = _Clock()
    monkeypatch.setattr(router_mod, "_TARGETS_CACHE", TargetsCache(clock=clock))
    calls: list[str] = []

    async def _fake_build_targets(**kwargs: Any) -> Any:
        calls.append(kwargs["market"])
        from app.services.research_candles import session_minutes_collector as sc

        return sc.TargetSet(symbols=["005930"], by_origin={}, errors=[], truncated={})

    monkeypatch.setattr(mi, "build_targets", _fake_build_targets)

    class _NoKis:
        async def fetch_my_stocks(self) -> list[dict[str, Any]]:
            return []

        async def fetch_my_us_stocks(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr("app.services.brokers.kis.client.KISClient", lambda: _NoKis())

    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="https://test"
    ) as client:
        first = await client.get(
            f"{_TARGETS_PATH}?market=kr", headers={_HEADER: _TOKEN}
        )
        clock.advance(20)
        second = await client.get(
            f"{_TARGETS_PATH}?market=kr", headers={_HEADER: _TOKEN}
        )

    assert first.status_code == 200 and second.status_code == 200
    assert calls == ["kr"]  # the second call was served from the cache
    body = second.json()
    assert body["computed_at"] == first.json()["computed_at"]
    assert body["age_seconds"] == 20.0
    assert body["market"] == "kr"
    assert body["targeted_symbols"] == ["005930"]
    assert "stale_reason" not in body

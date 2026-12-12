"""Acceptance fixtures for the stored-first, fetch-once market-context engine (hk 8849)."""

import asyncio
import datetime as dt
import time
from dataclasses import dataclass, field

import pytest

from app.services.market_context import engine
from app.services.market_context.engine import (
    BudgetExceeded,
    CalendarUnavailable,
    Observation,
    PartSpec,
    ProviderFetchError,
    ProviderLimiter,
    resolve_part,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

T0 = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)
MAX_AGE = dt.timedelta(hours=1)


def _fresh(items, as_of):
    return max(o.event_time for o in items) >= as_of - MAX_AGE


@dataclass
class FakeStore:
    """An in-memory stand-in for the table and the collector/writer pair."""

    rows: list[Observation] = field(default_factory=list)
    fetch_rows: list[Observation] = field(default_factory=list)
    fetch_error: Exception | None = None
    sends_per_fetch: int = 1
    fetches: int = 0

    async def read(self, as_of):
        return [r for r in self.rows if r.event_time <= as_of]

    async def fetch(self, as_of, on_send):
        self.fetches += 1
        for _ in range(self.sends_per_fetch):
            on_send()
        if self.fetch_error is not None:
            raise self.fetch_error
        self.rows.extend(self.fetch_rows)
        self.fetch_rows = []

    def spec(self, provider="usdm_public") -> PartSpec:
        return PartSpec(
            name="fake",
            source="fake_source",
            provider=provider,
            fetch_cost=1,
            read=self.read,
            fetch=self.fetch,
            is_fresh=_fresh,
        )


def _obs(event, known, **data):
    return Observation(event_time=event, known_at=known, data=data or {"v": "1"})


async def _resolve(spec, *, as_of=T0, live=True, now=None, deadline=None):
    clock_now = now or (lambda: T0 + dt.timedelta(seconds=5))
    return await resolve_part(
        spec,
        as_of=as_of,
        live=live,
        deadline=deadline if deadline is not None else time.monotonic() + 60,
        now=clock_now,
    )


@pytest.fixture(autouse=True)
def _fresh_limiters(monkeypatch):
    monkeypatch.setattr(engine, "_LIMITERS", {})
    monkeypatch.setitem(engine._PROVIDER_INTERVALS, "usdm_public", 0.0)


async def test_stored_value_is_returned_with_zero_provider_calls():
    store = FakeStore(
        rows=[_obs(T0 - dt.timedelta(minutes=10), T0 - dt.timedelta(minutes=9))]
    )
    part = await _resolve(store.spec())
    assert part.status == "ok"
    assert part.provider_calls == 0 and store.fetches == 0
    assert part.backfilled is False
    assert part.items[0]["backfilled"] is False
    assert part.items[0]["event_time"] == (T0 - dt.timedelta(minutes=10)).isoformat()
    assert part.basis_time == T0 - dt.timedelta(minutes=10)


async def test_missing_value_is_fetched_once_written_and_then_served_from_storage():
    store = FakeStore(
        fetch_rows=[_obs(T0 - dt.timedelta(minutes=1), T0 + dt.timedelta(seconds=2))]
    )
    first = await _resolve(store.spec())
    assert first.status == "fetched"
    assert first.provider_calls == 1 and store.fetches == 1
    assert first.backfilled is False  # live: a value received now is known now
    assert len(store.rows) == 1

    later = lambda: T0 + dt.timedelta(minutes=2)  # noqa: E731
    second = await _resolve(store.spec(), as_of=T0 + dt.timedelta(minutes=2), now=later)
    assert second.status == "ok"
    assert second.provider_calls == 0 and store.fetches == 1


async def test_past_as_of_returns_a_fetched_value_only_as_backfilled():
    past = T0 - dt.timedelta(days=2)
    store = FakeStore(
        fetch_rows=[_obs(past - dt.timedelta(minutes=3), T0)]  # first received "now"
    )
    part = await _resolve(store.spec(), as_of=past, live=False)
    assert part.status == "backfilled"
    assert part.backfilled is True
    assert part.provider_calls == 1
    item = part.items[0]
    assert item["backfilled"] is True
    assert item["event_time"] == (past - dt.timedelta(minutes=3)).isoformat()
    assert item["known_at"] == T0.isoformat()  # never presented as known at as_of


async def test_stored_value_first_received_after_as_of_is_backfilled_without_a_fetch():
    past = T0 - dt.timedelta(days=1)
    store = FakeStore(
        rows=[_obs(past - dt.timedelta(minutes=5), past + dt.timedelta(hours=3))]
    )
    part = await _resolve(store.spec(), as_of=past, live=False)
    assert part.status == "backfilled" and part.backfilled is True
    assert part.provider_calls == 0 and store.fetches == 0


async def test_value_known_at_past_as_of_stays_ok_even_if_newer_data_exists():
    past = T0 - dt.timedelta(days=1)
    store = FakeStore(
        rows=[
            _obs(
                past - dt.timedelta(minutes=5), past - dt.timedelta(minutes=4), v="old"
            ),
            _obs(T0 - dt.timedelta(minutes=5), T0 - dt.timedelta(minutes=4), v="new"),
        ]
    )
    part = await _resolve(store.spec(), as_of=past, live=False)
    assert part.status == "ok"
    assert [item["v"] for item in part.items] == ["old"]


async def test_provider_failure_is_not_available_with_reason_and_class():
    store = FakeStore(fetch_error=RuntimeError("secret provider text"))
    part = await _resolve(store.spec())
    assert part.status == "not_available"
    assert part.reason == "provider_error"
    assert part.error_class == "RuntimeError"
    assert "secret" not in part.model_dump_json()
    assert part.provider_calls == 1 and part.items == []


async def test_collector_reported_error_class_is_surfaced():
    store = FakeStore(fetch_error=ProviderFetchError("SettledDataUnavailable"))
    part = await _resolve(store.spec())
    assert part.reason == "provider_error"
    assert part.error_class == "SettledDataUnavailable"


async def test_fetch_that_stores_nothing_usable_is_no_data_at_as_of():
    store = FakeStore()
    part = await _resolve(store.spec())
    assert part.status == "not_available" and part.reason == "no_data_at_as_of"
    assert part.provider_calls == 1


async def test_stale_stored_value_triggers_the_fetch():
    store = FakeStore(
        rows=[_obs(T0 - dt.timedelta(hours=5), T0 - dt.timedelta(hours=5))],
        fetch_rows=[_obs(T0 - dt.timedelta(minutes=1), T0 + dt.timedelta(seconds=1))],
    )
    part = await _resolve(store.spec())
    assert part.status == "fetched" and store.fetches == 1


async def test_read_failure_is_not_available_and_does_not_fetch():
    store = FakeStore()

    async def boom(_as_of):
        raise OSError("db down")

    spec = store.spec()
    spec = PartSpec(**{**spec.__dict__, "read": boom})
    part = await _resolve(spec)
    assert part.status == "not_available" and part.reason == "read_failed"
    assert part.error_class == "OSError" and store.fetches == 0


async def test_calendar_unavailable_is_its_own_reason():
    store = FakeStore()

    def fresh(_items, _as_of):
        raise CalendarUnavailable

    spec = PartSpec(**{**store.spec().__dict__, "is_fresh": fresh})
    store.rows.append(_obs(T0, T0 - dt.timedelta(minutes=1)))
    part = await _resolve(spec)
    assert part.status == "not_available" and part.reason == "calendar_unavailable"


async def test_budget_exhaustion_is_rate_limited_without_a_provider_call(monkeypatch):
    monkeypatch.setitem(engine._PROVIDER_INTERVALS, "usdm_public", 10.0)
    store = FakeStore()
    limiter = engine.provider_limiter("usdm_public")
    await limiter.acquire(deadline=1e18, cost=5)  # another caller holds the budget
    part = await _resolve(store.spec(), deadline=time.monotonic() + 1)
    assert part.status == "not_available" and part.reason == "rate_limited"
    assert part.provider_calls == 0 and store.fetches == 0


async def test_slow_provider_hits_the_request_deadline():
    store = FakeStore()

    async def slow(_as_of, _on_send):
        await asyncio.sleep(5)

    spec = PartSpec(**{**store.spec().__dict__, "fetch": slow})
    part = await resolve_part(
        spec,
        as_of=T0,
        live=True,
        deadline=time.monotonic() + 0.05,
        now=lambda: T0,
    )
    assert part.reason == "deadline_exceeded"


async def test_one_failing_part_does_not_change_another_parts_result():
    good = FakeStore(rows=[_obs(T0, T0 - dt.timedelta(minutes=1))])
    bad = FakeStore(fetch_error=RuntimeError("x"))
    parts = await asyncio.gather(_resolve(bad.spec()), _resolve(good.spec()))
    assert [p.status for p in parts] == ["not_available", "ok"]


async def test_limiter_waits_for_its_slot_and_refuses_past_the_deadline():
    now = [0.0]
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    limiter = ProviderLimiter(1.0, clock=lambda: now[0], sleep=sleep)
    await limiter.acquire(deadline=10.0, cost=2)  # slots at 0 and 1
    await limiter.acquire(deadline=10.0)  # next slot at 2
    assert slept == [2.0]
    with pytest.raises(BudgetExceeded):
        await limiter.acquire(deadline=2.5, cost=1)  # next free is 3 > deadline
    assert slept == [2.0]  # a refused reservation consumes nothing and never sleeps
    await limiter.acquire(deadline=10.0)
    assert slept == [2.0, 1.0]


async def test_reason_vocabulary_is_closed():
    assert set(engine.REASONS) == {
        "read_failed",
        "provider_error",
        "rate_limited",
        "deadline_exceeded",
        "no_data_at_as_of",
        "calendar_unavailable",
        "symbol_not_supported",
        "market_not_supported",
    }

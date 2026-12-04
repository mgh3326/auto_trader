from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from fakeredis import FakeAsyncRedis

from app.services.research_candles import minute_requests as requests
from app.services.research_candles import session_minutes_collector as collector

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 12, 2, 2, 0, 10, tzinfo=UTC)
KEY = requests.RequestKey(
    market="kr", symbol="207940", venue="NTX", session="NXT_OVERLAP"
)


async def test_request_coalesces_without_renewing_ttl():
    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = requests.RequestStore(redis)
        first = await store.submit(KEY, NOW, eligible=True)
        assert first.status.state == "queued" and first.created
        request_id = first.status.request_id
        await redis.expire(KEY.storage_key, 10)
        duplicate = await store.submit(KEY, NOW, eligible=True)
        assert duplicate.status.state == "queued" and not duplicate.created
        assert duplicate.status.request_id == request_id
        assert 0 < await redis.ttl(KEY.storage_key) <= 10

        [record] = await store.pending("kr", NOW)
        claimed = await store.claim(record, NOW)
        assert claimed is not None
        assert await store.claim(record, NOW) is None
        assert (await store.get(KEY)).state == "collecting"
        assert await store.pending("kr", NOW) == []
        assert await store.pending("kr", NOW + timedelta(minutes=11)) == [claimed]
        await redis.pexpire(KEY.storage_key, 0)
        await store.finish(claimed, first=NOW, last=NOW)
        assert (await store.get(KEY)).state == "expired"
        assert await store.pending("kr", NOW) == []
        assert (await store.submit(KEY, NOW, eligible=True)).status.state == "queued"


async def test_unsupported_venue_session_is_never_pending():
    async with FakeAsyncRedis(decode_responses=True) as redis:
        db = AsyncMock()
        store = requests.RequestStore(redis)
        key = requests.RequestKey(
            market="kr", symbol="207940", venue="KRX", session="NXT_OVERLAP"
        )
        assert not await requests.supported(db, key)
        db.scalar.assert_not_awaited()
        assert (
            await store.submit(key, NOW, eligible=False)
        ).status.state == "unsupported"
        assert (await store.get(key)).state == "unsupported"
        assert await store.pending("kr", NOW) == []


def frame(*clocks):
    return pd.DataFrame(
        [
            {
                "datetime": f"2026-12-02 {clock}:00",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
                "value": 1,
            }
            for clock in clocks
        ]
    )


async def test_collector_pages_and_writes_only_the_requested_venue_and_session(
    monkeypatch,
):
    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = requests.RequestStore(redis)
        await store.submit(KEY, NOW, eligible=True)
        pending = await store.pending("kr", NOW)
        kis = AsyncMock()
        kis.inquire_minute_chart.side_effect = [
            frame("10:59", "11:00"),
            frame("10:00", "10:59"),
            frame("08:49", "09:00", "10:00"),
        ]
        writer = AsyncMock()
        writer.insert.return_value = (3, 0)
        monkeypatch.setattr(
            "app.services.kis_p2_active.pilot_active", AsyncMock(return_value=False)
        )
        report = await collector.collect(
            market="kr",
            symbols=[KEY.symbol],
            kis=kis,
            writer=writer,
            nxt_eligible=[KEY.symbol],
            requests=pending,
            request_store=store,
            on_demand_only={KEY.symbol},
            clock=lambda: NOW,
        )
        assert report["errors"] == 0
        assert report["backfill_pages"] == 2
        assert [
            call.kwargs["market"] for call in kis.inquire_minute_chart.await_args_list
        ] == ["NX"] * 3
        bars = writer.insert.await_args.args[0]
        assert {bar.venue for bar in bars} == {"NTX"}
        assert {bar.session_segment for bar in bars} == {"NXT_OVERLAP"}
        assert writer.insert.await_args.kwargs["retrieved_at"] == NOW
        assert writer.insert.await_args.kwargs["batch_id"].startswith(
            f"ondemand-{pending[0].request_id}-"
        )
        status = await store.get(KEY)
        assert status.state == "filled"
        assert status.first_bar_time == datetime(2026, 12, 2, 0, tzinfo=UTC)
        assert status.last_bar_time == datetime(2026, 12, 2, 1, 59, tzinfo=UTC)


async def test_provider_failure_returns_request_to_next_collector_run(monkeypatch):
    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = requests.RequestStore(redis)
        submitted = await store.submit(KEY, NOW, eligible=True)
        [record] = await store.pending("kr", NOW)
        kis = AsyncMock()
        kis.inquire_minute_chart.side_effect = TimeoutError
        monkeypatch.setattr(
            "app.services.kis_p2_active.pilot_active", AsyncMock(return_value=False)
        )

        report = await collector.collect(
            market="kr",
            symbols=[KEY.symbol],
            kis=kis,
            writer=AsyncMock(),
            nxt_eligible=[KEY.symbol],
            requests=[record],
            request_store=store,
            on_demand_only={KEY.symbol},
            clock=lambda: NOW,
        )

        [retry] = await store.pending("kr", NOW)
        status = await store.get(KEY)
        assert report["errors"] == 1
        assert status.state == retry.state == "queued"
        assert status.request_id == submitted.status.request_id
        assert retry.last_attempt_at == NOW


async def test_filled_request_requeues_only_for_newer_missing_minutes():
    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = requests.RequestStore(redis)
        await store.submit(KEY, NOW, eligible=True)
        [record] = await store.pending("kr", NOW)
        claimed = await store.claim(record, NOW)
        assert claimed is not None
        await store.finish(claimed, first=NOW - timedelta(hours=1), last=NOW)
        await redis.expire(KEY.storage_key, 30)
        later = NOW + timedelta(minutes=45)
        assert (
            await store.submit(KEY, later, eligible=True, newest_missing=NOW)
        ).status.state == "filled"
        assert (
            await store.submit(KEY, later, eligible=True, newest_missing=later)
        ).status.state == "queued"
        [requeued] = await store.pending("kr", later)
        assert requeued.key.storage_key == KEY.storage_key
        assert 0 < await redis.ttl(KEY.storage_key) <= 30


async def test_collection_status_counts_only_committed_request_transitions(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "COLLECTION_STATUS_ENABLED", True)
    observed = AsyncMock()
    monkeypatch.setattr(requests, "record_minute_request_event", observed)
    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = requests.RequestStore(redis)
        await store.submit(KEY, NOW, eligible=True)
        await store.submit(KEY, NOW, eligible=True)
        [record] = await store.pending("kr", NOW)
        claimed = await store.claim(record, NOW)
        assert claimed is not None
        await store.finish(claimed, first=NOW, last=NOW)
        await store.finish(claimed, first=NOW, last=NOW)
        assert (await store.get(KEY)).state == "filled"

    assert [entry.args[3] for entry in observed.await_args_list] == ["count", "filled"]

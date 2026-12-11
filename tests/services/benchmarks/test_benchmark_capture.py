from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.benchmarks import capture
from app.services.benchmarks.store import BenchmarkRun


@pytest.mark.asyncio
async def test_same_provider_burst_does_not_checkout_follower_connections(monkeypatch):
    import asyncio
    from uuid import uuid4

    day = date(2026, 12, 11)
    run = BenchmarkRun(
        uuid4(), "quantus_signals", "rs", day, datetime.now(UTC), {}, {}, "partial"
    )
    arrived = asyncio.Event()
    release = asyncio.Event()

    async def fetch():
        arrived.set()
        await release.wait()
        return run

    def session():
        db = MagicMock()
        db.execute = AsyncMock()
        db.execute.return_value.scalar_one = MagicMock(return_value=True)
        return db

    monkeypatch.setattr(capture, "latest", AsyncMock(return_value=None), raising=False)
    monkeypatch.setattr(capture, "publish", AsyncMock())
    leader_db, follower_db = session(), session()
    leader = asyncio.create_task(
        capture.capture(leader_db, run.provider, "rs", day, fetch)
    )
    await asyncio.wait_for(arrived.wait(), timeout=2)
    follower = asyncio.create_task(
        capture.capture(follower_db, run.provider, "rs", day, fetch)
    )
    try:
        await asyncio.sleep(0)
        follower_db.execute.assert_not_awaited()
        assert "pg_try_advisory_xact_lock" in str(leader_db.execute.await_args.args[0])
    finally:
        release.set()
        assert await leader == await follower == run
    assert capture.publish.await_count == 1


@pytest.mark.asyncio
async def test_busy_database_lock_releases_transaction_without_upstream_call():
    db = MagicMock()
    db.execute = AsyncMock()
    db.execute.return_value.scalar_one = MagicMock(return_value=False)
    fetch = AsyncMock()
    with pytest.raises(capture.CaptureBusy):
        await capture.capture(db, "quantus_signals", "rs", date(2026, 12, 11), fetch)
    db.execute.assert_awaited_once()
    db.begin.return_value.__aexit__.assert_awaited_once()
    fetch.assert_not_awaited()

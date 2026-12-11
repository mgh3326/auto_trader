from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.benchmarks import capture
from app.services.benchmarks.store import BenchmarkRun


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [True, False])
async def test_capture_replays_concurrent_publication_and_fetches_again_later(
    monkeypatch, concurrent
):
    from uuid import uuid4

    started = datetime(2026, 12, 11, 8, tzinfo=UTC)
    day = date(2026, 12, 11)
    previous = BenchmarkRun(
        uuid4(),
        "quantus_signals",
        "rs",
        day,
        started + timedelta(seconds=1 if concurrent else -1),
        {},
        {},
        "failed",
        failure_reason="rate_limited",
    )
    db = MagicMock()
    db.execute = AsyncMock()
    db.execute.return_value.scalar_one = MagicMock(return_value=started)
    monkeypatch.setattr(capture, "latest", AsyncMock(return_value=previous))
    monkeypatch.setattr(capture, "publish", AsyncMock())
    fetch = AsyncMock(return_value=previous)
    assert await capture.capture(db, "quantus_signals", "rs", day, fetch) == previous
    assert fetch.await_count == (0 if concurrent else 1)
    assert capture.publish.await_count == fetch.await_count
    assert "pg_advisory_xact_lock" in str(db.execute.await_args_list[1].args[0])

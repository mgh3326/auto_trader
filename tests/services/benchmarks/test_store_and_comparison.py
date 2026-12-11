from dataclasses import replace
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.services.benchmarks.comparison import compare_membership
from app.services.benchmarks.store import BenchmarkRow, BenchmarkRun, latest, publish


@pytest.fixture
def snapshot():
    return BenchmarkRun(
        run_id=uuid4(),
        provider="quantus_screener",
        preset="low_per",
        day=date(2026, 12, 11),
        fetched_at=datetime(2026, 12, 11, 8, tzinfo=UTC),
        parameters={"sort_by": "market_cap"},
        evidence={"close_date": "2026-12-11"},
        status="partial",
        rows=(
            BenchmarkRow(
                "KRX", "005930", "005930", 1, {"per": {"value": "5.0200", "unit": "x"}}
            ),
            BenchmarkRow("KRX", "000270", "000270", 11, {}),
        ),
        total=20,
        truncated=True,
    )


@pytest.mark.asyncio
async def test_store_and_replay_preserves_source_ranks_and_values(snapshot):
    db = AsyncMock()
    await publish(db, snapshot)
    run, stored_rows = [call.args[1] for call in db.execute.await_args_list]
    assert run["observed"] == 2
    assert stored_rows[0]["values"]["per"]["value"] == "5.0200"
    read_run = Mock()
    read_run.mappings.return_value.one_or_none.return_value = {
        **run,
        "session_date": run["session"],
        "source_parameters": run["parameters"],
        "session_evidence": run["evidence"],
    }
    read_rows = Mock()
    read_rows.mappings.return_value = [
        {k: v for k, v in row.items() if k != "run_id"} for row in stored_rows
    ]
    db.execute.side_effect = [read_run, read_rows]
    assert (
        await latest(db, snapshot.provider, snapshot.preset, snapshot.day) == snapshot
    )


def test_compare_uses_observed_membership_and_real_ranks(snapshot):
    assert compare_membership(
        snapshot,
        {"005930": 10, "000660": 11},
        {"000270": "missing_roe"},
        ours_ranked=True,
        theirs_ranked=True,
    ) == {
        "status": "observed_only",
        "overlap_at_10": 1,
        "overlap_all": 1,
        "ours_only": ["000660"],
        "theirs_only": [{"symbol": "000270", "reason": "missing_roe"}],
    }


def test_compare_unranked_failed_and_not_computable(snapshot):
    assert (
        compare_membership(
            snapshot, {"005930": None}, {}, ours_ranked=False, theirs_ranked=False
        )["overlap_at_10"]
        is None
    )
    failed = replace(snapshot, status="failed", rows=(), failure_reason="rate_limited")
    assert (
        compare_membership(
            failed, {"005930": 1}, {}, ours_ranked=True, theirs_ranked=True
        )["overlap_all"]
        is None
    )
    assert compare_membership(
        snapshot, {}, {}, ours_ranked=True, theirs_ranked=True, not_computable=True
    )["theirs_only"] == [
        {"symbol": "000270", "reason": "not_computable"},
        {"symbol": "005930", "reason": "not_computable"},
    ]

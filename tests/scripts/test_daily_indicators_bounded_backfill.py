from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
import yaml

from app.services.daily_indicators import _row_chunks
from scripts import backfill_daily_indicators as backfill
from scripts import refresh_us_daily_indicators as refresh_us

ROOT = __import__("pathlib").Path(__file__).resolve().parents[2]


def test_backfill_defaults_bound_pi_work_and_keep_preview_default():
    args = backfill.parse_args(["--market", "us", "--sessions", "2"])
    assert (args.batch_size, args.pause_seconds, args.max_rows) == (100, 1.0, 100)
    assert not args.commit


def test_indicator_insert_rows_are_split_at_statement_cap():
    rows = [{"symbol": str(index)} for index in range(7)]
    assert [len(chunk) for chunk in _row_chunks(rows, 3)] == [3, 3, 1]


@pytest.mark.asyncio
async def test_backfill_batches_symbols_and_paces_between_batches(monkeypatch):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(backfill.asyncio, "sleep", sleep)
    groups = list(backfill.batches(["A", "B", "C", "D", "E"], 2))
    assert groups == [["A", "B"], ["C", "D"], ["E"]]
    for index in range(len(groups)):
        await backfill.pause_between_batches(index, len(groups), 0.25)
    assert sleeps == [0.25, 0.25]


def test_us_refresh_selects_only_latest_settled_session(monkeypatch):
    called = []
    expected = date(2026, 12, 11)

    def settled(market, count, *, now):
        called.append((market, count, now))
        return [expected]

    monkeypatch.setattr("app.services.daily_indicators.settled_sessions", settled)
    now = __import__("datetime").datetime(
        2026, 12, 12, tzinfo=__import__("datetime").UTC
    )
    assert refresh_us.latest_session(now) == expected
    assert called == [("us", 1, now)]


def test_refresh_refuses_when_either_regular_session_is_open(monkeypatch):
    from scripts import refresh_us_daily_indicators as module

    def bounds(market, day):
        if market == "kr":
            return (opened_at, closed_at)
        return None

    opened_at = datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    closed_at = datetime(2026, 12, 12, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(module, "regular_session_bounds", bounds)
    monkeypatch.setattr(module, "trading_session_status", lambda *_: "open")
    assert not module.outside_regular_sessions(datetime(2026, 12, 12, 1, 0, tzinfo=UTC))


@pytest.mark.asyncio
async def test_scheduled_refresh_commits_each_symbol_batch(monkeypatch):
    from app.services import daily_indicators
    from scripts import refresh_us_daily_indicators as module

    events = []

    async def symbols(*_args):
        return [f"SYM{i}" for i in range(205)]

    async def build(_db, market, session, *, symbols, **kwargs):
        events.append(("build", len(symbols), kwargs["max_rows_per_statement"]))
        return len(symbols)

    class FakeDB:
        async def rollback(self):
            events.append(("rollback",))

        async def commit(self):
            events.append(("commit",))

    async def pause(index, total, seconds):
        events.append(("pause", index, total, seconds))

    monkeypatch.setattr(module, "session_symbols", symbols)
    monkeypatch.setattr(module, "pause_between_batches", pause)
    # refresh_session re-reads the live clock between batches; pin it outside
    # the KR/US regular sessions so the test does not depend on when it runs.
    monkeypatch.setattr(module, "outside_regular_sessions", lambda _now: True)
    monkeypatch.setattr(daily_indicators, "build_daily_indicators", build)
    result = await module.refresh_session(
        FakeDB(), date(2026, 12, 11), datetime(2026, 12, 12, tzinfo=UTC)
    )
    assert result == {
        "status": "ok",
        "session": "2026-12-11",
        "symbols": 205,
        "batches": 3,
        "inserted": 205,
    }
    assert events == [
        ("rollback",),
        ("build", 100, 100),
        ("commit",),
        ("pause", 0, 3, 1.0),
        ("build", 100, 100),
        ("commit",),
        ("pause", 1, 3, 1.0),
        ("build", 5, 100),
        ("commit",),
        ("pause", 2, 3, 1.0),
    ]


def test_us_indicator_dag_runs_fillwire_before_the_serial_refresh():
    path = ROOT / "deploy/dagu/at-batch2/at-batch2-daily-indicators-us.yaml"
    dag = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert dag["schedule"] == "CRON_TZ=UTC 30 22 * * 1-5"
    assert dag["max_active_runs"] == 1
    assert len(dag["steps"]) == 2
    fillwire, refresh = dag["steps"]
    assert fillwire["action"] == "dag.run"
    assert fillwire["with"]["dag"] == "fillwire-daily-candles-us"
    assert refresh["depends"] == ["fillwire"]
    script = refresh["run"]
    assert "scripts.refresh_us_daily_indicators" in script
    assert "--env-file /root/at-secrets/.env.api" in script
    readme = (path.parent / "README.md").read_text(encoding="utf-8")
    assert "scheduleless child" in readme
    assert "Python sync 스케줄" in readme


@pytest.mark.asyncio
async def test_backfill_without_symbol_selects_all_and_uses_unconditional_builder(
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from app.core import db as db_module
    from app.services import daily_indicators

    db = AsyncMock()
    db.__aenter__.return_value = db
    db.execute.return_value = [("AAA",), ("BBB",)]
    monkeypatch.setattr(db_module, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(
        daily_indicators,
        "settled_sessions",
        lambda *args, **kwargs: [date(2026, 12, 11)],
    )
    build = AsyncMock(return_value=0)
    monkeypatch.setattr(daily_indicators, "build_daily_indicators", build)

    await backfill.run(backfill.parse_args(["--market", "us", "--sessions", "1"]))

    build.assert_awaited_once()
    assert build.await_args.kwargs["symbols"] == ["AAA", "BBB"]
    assert build.await_args.kwargs["dry_run"]
    assert db.execute.await_count == 2

from __future__ import annotations

from datetime import date

import pytest
import yaml

from scripts import backfill_daily_indicators as backfill
from scripts import refresh_us_daily_indicators as refresh_us
from app.services.daily_indicators import _row_chunks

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


def test_us_indicator_dag_is_a_serial_post_fillwire_copy():
    path = ROOT / "deploy/dagu/at-batch2/at-batch2-daily-indicators-us.yaml"
    dag = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert dag["schedule"] == "CRON_TZ=UTC 0 23 * * 1-5"
    assert dag["max_active_runs"] == 1
    assert len(dag["steps"]) == 1
    script = dag["steps"][0]["script"]
    assert "scripts.refresh_us_daily_indicators" in script
    assert "--env-file /root/at-secrets/.env.api" in script
    assert "22:30 UTC" in (path.parent / "README.md").read_text(encoding="utf-8")

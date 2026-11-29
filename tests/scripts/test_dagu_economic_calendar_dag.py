"""hk 7202: static checks of the economic calendar Dagu copy.

The copy is not registered: nothing in the repository schedules it. These checks
pin its schedule, its KST window, the one collector command it may run, and that
the source is not listed as an expected freshness source while it is unregistered.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.services.market_events import expected_sources
from scripts import collect_economic_calendar

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG = ROOT / "deploy/dagu/at-economic-calendar/at-economic-calendar-hourly.yaml"
MODULE = "-m scripts.collect_economic_calendar"


def _doc() -> dict:
    return yaml.safe_load(DAG.read_text(encoding="utf-8"))


def _command() -> str:
    (step,) = _doc()["steps"]
    return step["command"]


def test_schedule_is_hourly_kst_between_six_and_twenty_three() -> None:
    doc = _doc()
    assert doc["schedule"] == "CRON_TZ=Asia/Seoul 0 6-23 * * *"
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}


def test_window_is_yesterday_to_seven_days_ahead_in_kst() -> None:
    command = _command()
    assert "--from-date $(TZ=Asia/Seoul date -d '1 day ago' +%F)" in command
    assert "--to-date $(TZ=Asia/Seoul date -d '7 days' +%F)" in command
    assert "America/New_York" not in command


def test_command_runs_the_collector_module_and_writes_with_commit() -> None:
    command = _command()
    assert MODULE in command
    assert command.count(MODULE) == 1
    assert "--commit" in command
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert "/root/at-secrets/.env.api" in command
    assert "--countries KR,US,CN,JP,EU" in command
    # The endpoint is anonymous: no provider key is passed to the container.
    assert "BENZINGA" not in command


def test_the_dag_window_is_accepted_by_the_real_argument_parser() -> None:
    """The arguments the DAG passes must parse, with ``--commit`` honoured."""
    argv = [
        "--from-date",
        "2026-11-28",
        "--to-date",
        "2026-12-05",
        "--countries",
        "KR,US,CN,JP,EU",
        "--commit",
    ]
    ns = collect_economic_calendar.parse_args(argv)
    assert ns.commit is True
    assert ns.countries == ("KR", "US", "CN", "JP", "EU")
    assert ns.to_date.isoformat() == "2026-12-05"


def test_the_dag_source_is_not_an_expected_freshness_source() -> None:
    """Brief item 3: a schedule is only a copy, so freshness must not expect it yet."""
    expected = expected_sources.EXPECTED_SOURCES
    assert all(source != "tradingview_calendar" for source, _c, _m in expected)
    for day in ("2026-11-26", "2026-11-28"):
        from datetime import date

        assert all(
            source != "tradingview_calendar"
            for source, _c, _m in expected_sources.expected_sources_for_date(
                date.fromisoformat(day)
            )
        )

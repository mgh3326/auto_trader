"""hk 7920: static checks of the call-summary Dagu copy (not registered)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "dagu"
    / "at-benzinga-call-summaries"
)
NAME = "at-benzinga-call-summaries-daily.yaml"


def _doc() -> dict:
    return yaml.safe_load((ROOT / NAME).read_text(encoding="utf-8"))


def test_the_directory_holds_exactly_this_copy() -> None:
    assert {p.name for p in ROOT.glob("*.yaml")} == {NAME}


def test_header_says_not_registered() -> None:
    header = (ROOT / NAME).read_text(encoding="utf-8").splitlines()[0]
    assert "등록은" in header and "설계 세션" in header


def test_schedule_is_weekday_new_york_and_single_run() -> None:
    doc = _doc()
    assert doc["schedule"] == "CRON_TZ=America/New_York 15 7 * * 1-5"
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}


def test_the_command_is_gated_committing_and_carries_no_key() -> None:
    (step,) = _doc()["steps"]
    command = step["command"]
    assert "-m scripts.ingest_benzinga_call_summaries" in command
    assert "-e BENZINGA_CALENDARS_ENABLED=true" in command
    assert "--commit" in command
    assert "--force" in command
    assert "BENZINGA_API_KEY=" not in command
    assert "--env-file /root/at-secrets/.env.benzinga" in command


def test_the_window_is_yesterday_through_today_in_new_york() -> None:
    (step,) = _doc()["steps"]
    assert "date -d '1 day ago' +%F" in step["command"]
    assert "TZ=America/New_York date +%F" in step["command"]

"""hk 6513: static checks of the Benzinga calendar Dagu copies."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-benzinga-calendars"

DAGS = {
    "at-benzinga-calendars-premarket.yaml": "30 7 * * 1-5",
    "at-benzinga-calendars-intraday.yaml": "*/30 9-16 * * 1-5",
}


def _step(name: str) -> str:
    doc = yaml.safe_load((ROOT / name).read_text())
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    assert doc["schedule"] == f"CRON_TZ=America/New_York {DAGS[name]}"
    (step,) = doc["steps"]
    return step["command"]


@pytest.mark.parametrize("name", sorted(DAGS))
def test_dag_uses_the_eastern_date_and_forces_a_refresh(name: str) -> None:
    """The DAG runs on an ET schedule, so its date argument must be ET too.

    A KST date is one day ahead of the observed US session after 10:00 ET, and
    ``skip_succeeded`` would freeze a day before its own session starts.
    ``--force`` is what makes a later tick re-read an already-succeeded
    partition so provider revisions are captured.
    """
    command = _step(name)
    assert "$(TZ=America/New_York date" in command
    assert "TZ=Asia/Seoul" not in command
    assert "--force" in command
    assert "--commit" in command
    assert "-e BENZINGA_CALENDARS_ENABLED=true" in command
    assert "-m scripts.ingest_benzinga_calendars" in command
    assert '"$(cat /root/at-run/deployed-digest)"' in command


@pytest.mark.parametrize("name", sorted(DAGS))
def test_every_scheduled_category_is_registered(name: str) -> None:
    """A DAG must not schedule a category the CLI rejects.

    ``--category economics`` is not the registry key (``economic``), so the
    whole step exited during argument validation before any ingestion.
    """
    from app.services.benzinga_calendars.spec import CATEGORIES

    command = _step(name)
    category_arg = command.split("--category ", 1)[1].split(" ", 1)[0]
    requested = [token for token in category_arg.split(",") if token]
    assert requested
    assert set(requested) <= set(CATEGORIES), (
        f"{name} schedules unregistered categories: "
        f"{sorted(set(requested) - set(CATEGORIES))}"
    )


def test_short_interest_is_not_scheduled_without_a_symbol_list() -> None:
    for name in DAGS:
        assert "short_interest" not in _step(name)


@pytest.mark.parametrize("name", sorted(DAGS))
def test_dag_uses_both_benzinga_env_files_in_order(name: str) -> None:
    command = _step(name)
    text = (ROOT / name).read_text(encoding="utf-8")
    assert (
        "--env-file /root/at-secrets/.env.api --env-file /root/at-secrets/.env.benzinga"
        in command
    )
    assert "PROPOSAL" not in text.splitlines()[0]
    assert "어디에도 등록되어 있지 않다" not in text.splitlines()[0]


def test_the_intraday_step_targets_a_single_day_and_the_premarket_a_week() -> None:
    intraday = _step("at-benzinga-calendars-intraday.yaml")
    assert "--date " in intraday
    assert "--from-date" not in intraday

    premarket = _step("at-benzinga-calendars-premarket.yaml")
    assert "--from-date $(TZ=America/New_York date -d '3 days ago' +%F)" in premarket
    assert "--to-date $(TZ=America/New_York date -d '7 days' +%F)" in premarket

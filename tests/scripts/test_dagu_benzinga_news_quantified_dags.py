"""hk 7188: static checks of the NewsQuantified Dagu copies (not registered)."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "dagu"
ROOT = DEPLOY / "at-benzinga-news-quantified"

DAGS = {
    "at-benzinga-news-quantified-premarket.yaml": "30 7 * * 1-5",
    "at-benzinga-news-quantified-intraday.yaml": "*/30 9-16 * * 1-5",
}
_TODAY = "$(TZ=America/New_York date +%F)"
_THREE_DAYS_AGO = "$(TZ=America/New_York date -d '3 days ago' +%F)"


def _step(name: str) -> str:
    doc = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    assert doc["schedule"] == f"CRON_TZ=America/New_York {DAGS[name]}"
    (step,) = doc["steps"]
    return step["command"]


def test_the_directory_holds_exactly_these_copies() -> None:
    assert {p.name for p in ROOT.glob("*.yaml")} == set(DAGS)


def test_the_cadence_matches_the_calendar_copies() -> None:
    calendars = DEPLOY / "at-benzinga-calendars"
    for kind in ("premarket", "intraday"):
        ours = yaml.safe_load(
            (ROOT / f"at-benzinga-news-quantified-{kind}.yaml").read_text()
        )
        theirs = yaml.safe_load(
            (calendars / f"at-benzinga-calendars-{kind}.yaml").read_text()
        )
        assert ours["schedule"] == theirs["schedule"]


@pytest.mark.parametrize("name", sorted(DAGS))
def test_header_says_not_registered(name: str) -> None:
    header = (ROOT / name).read_text(encoding="utf-8").splitlines()[0]
    assert "저장소가 등록하지 않는다" in header


@pytest.mark.parametrize("name", sorted(DAGS))
def test_command_is_gated_committing_and_carries_no_key(name: str) -> None:
    command = _step(name)
    assert "-m scripts.ingest_benzinga_news_quantified" in command
    assert "-e BENZINGA_CALENDARS_ENABLED=true" in command
    assert "--commit" in command
    assert "TZ=Asia/Seoul" not in command
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert (
        "--env-file /root/at-secrets/.env.api --env-file /root/at-secrets/.env.benzinga"
        in command
    )
    for word in ("BENZINGA_API_KEY=", "token="):
        assert word not in command


@pytest.mark.parametrize(
    ("name", "dates"),
    [
        (
            "at-benzinga-news-quantified-premarket.yaml",
            {_THREE_DAYS_AGO: "2026-11-27", _TODAY: "2026-11-30"},
        ),
        ("at-benzinga-news-quantified-intraday.yaml", {_TODAY: "2026-11-30"}),
    ],
)
def test_the_cli_accepts_the_scheduled_arguments(
    name: str, dates: dict[str, str]
) -> None:
    """The real parser reads the shipped command, with the dates filled in."""
    from scripts import ingest_benzinga_news_quantified as cli

    command = _step(name)
    arguments = command.split("-m scripts.ingest_benzinga_news_quantified ", 1)[1]
    for expression, value in dates.items():
        assert expression in arguments
        arguments = arguments.replace(expression, value)
    ns = cli.parse_args(shlex.split(arguments))

    assert ns.commit is True
    assert ns.symbols == ()
    assert ns.to_date.isoformat() == "2026-11-30"
    expected_from = "2026-11-27" if "premarket" in name else "2026-11-30"
    assert ns.from_date.isoformat() == expected_from

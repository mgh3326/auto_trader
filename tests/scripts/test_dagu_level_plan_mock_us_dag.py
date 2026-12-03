"""hk 8212 — the US Dagu copy is present, shaped like the CLI and not registered."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy" / "dagu" / "at-level-plan-mock"
DAG = DAG_DIR / "at-level-plan-mock-us.yaml"


def _doc() -> dict:
    return yaml.safe_load(DAG.read_text())


def test_dag_copy_runs_the_alpaca_venue_over_the_us_extended_day() -> None:
    doc = _doc()
    # 04:00-19:59 ET, weekdays: pre-market, regular and after-hours
    assert doc["schedule"] == ["CRON_TZ=America/New_York * 4-19 * * 1-5"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    command = step["command"]
    assert (
        "-m scripts.level_plan_mock_executor --venue alpaca_paper --once --confirm"
        in command
    )
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert "--env-file /root/at-secrets/.env.api" in command
    assert "--rm --init" in command
    assert step["timeout_sec"] < 60  # ends before the next minute's run is due


def test_the_command_matches_the_real_cli() -> None:
    from scripts.level_plan_mock_executor import build_parser

    command = _doc()["steps"][0]["command"]
    args = command.split("scripts.level_plan_mock_executor", 1)[1].split()
    parsed = build_parser().parse_args(args)
    assert (parsed.venue, parsed.confirm, parsed.once) == ("alpaca_paper", True, True)
    assert "--arm" not in args
    assert parsed.order_style == "both"


def test_the_command_reads_only_the_us_market_never_the_day_market() -> None:
    # `us_day` has no Alpaca session; the executor reads the `us` market only.
    assert "us_day" not in _doc()["steps"][0]["command"]


def test_no_deploy_script_registers_the_dag() -> None:
    name = "at-level-plan-mock-us"
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or path.suffix not in {".sh", ".py", ".yaml", ".yml"}:
            continue
        if DAG_DIR in path.parents:
            continue
        if name in path.read_text(errors="ignore"):
            raise AssertionError(f"{path} registers or references {name}")

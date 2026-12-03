"""hk 8211 — the Dagu copy is present and not registered anywhere."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy" / "dagu" / "at-level-plan-mock"


def test_dag_copy_runs_the_executor_every_minute() -> None:
    doc = yaml.safe_load((DAG_DIR / "at-level-plan-mock.yaml").read_text())
    assert doc["schedule"] == ["CRON_TZ=UTC * * * * *"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    command = step["command"]
    assert (
        "-m scripts.level_plan_mock_executor --venue binance_spot_demo --once --confirm"
        in command
    )
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert "--env-file /root/at-secrets/.env.api" in command
    assert "--rm --init" in command
    # a run must end before the next minute's run is due
    assert step["timeout_sec"] < 60


def test_the_command_matches_the_real_cli() -> None:
    from scripts.level_plan_mock_executor import build_parser

    doc = yaml.safe_load((DAG_DIR / "at-level-plan-mock.yaml").read_text())
    command = doc["steps"][0]["command"]
    args = command.split("scripts.level_plan_mock_executor", 1)[1].split()
    parsed = build_parser().parse_args(args)
    assert parsed.confirm is True and parsed.once is True
    assert parsed.arm == "full_score"
    assert parsed.venue == "binance_spot_demo"


def test_no_deploy_script_registers_the_dag() -> None:
    name = "at-level-plan-mock"
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or path.suffix not in {".sh", ".py", ".yaml", ".yml"}:
            continue
        if DAG_DIR in path.parents:
            continue
        if name in path.read_text(errors="ignore"):
            raise AssertionError(f"{path} registers or references {name}")

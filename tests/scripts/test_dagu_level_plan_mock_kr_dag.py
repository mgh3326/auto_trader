"""hk 8411 — the KR Dagu copy is present, shaped like the CLI and not registered."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy" / "dagu" / "at-level-plan-mock"
DAG = DAG_DIR / "at-level-plan-mock-kr.yaml"


def _doc() -> dict:
    return yaml.safe_load(DAG.read_text())


def test_dag_copy_starts_once_on_weekdays_and_loops_until_the_plan_expiry() -> None:
    doc = _doc()
    # 08:55 KST start; manage-only passes keep running until 23:59 KST
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul 55 8 * * 1-5"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    command = step["command"]
    assert "-m scripts.level_plan_mock_executor --venue kis_mock" in command
    assert "--loop --interval 60 --confirm" in command
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert "--env-file /root/at-secrets/.env.api" in command
    assert "--rm --init" in command
    # 08:55 + 15h10m = 00:05 KST, six minutes past the default expiry
    assert step["timeout_sec"] == 54600


def test_the_command_matches_the_real_cli() -> None:
    from scripts.level_plan_mock_executor import build_parser

    command = _doc()["steps"][0]["command"]
    args = command.split("scripts.level_plan_mock_executor", 1)[1].split()
    parsed = build_parser().parse_args(args)
    assert (parsed.venue, parsed.confirm, parsed.loop) == ("kis_mock", True, True)
    assert parsed.interval == 60


def test_the_command_reads_only_the_market_the_mock_account_trades() -> None:
    command = _doc()["steps"][0]["command"]
    assert "kr_nxt" not in command and "us_day" not in command


def test_no_deploy_script_registers_the_dag() -> None:
    name = "at-level-plan-mock-kr"
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or path.suffix not in {".sh", ".py", ".yaml", ".yml"}:
            continue
        if DAG_DIR in path.parents:
            continue
        if name in path.read_text(errors="ignore"):
            raise AssertionError(f"{path} registers or references {name}")

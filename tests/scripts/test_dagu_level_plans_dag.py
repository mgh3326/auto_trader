"""hk 7464 — Dagu copy present, not registered."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy" / "dagu" / "at-level-plans"


def test_dag_copy_runs_after_the_bundle_and_before_the_open() -> None:
    doc = yaml.safe_load((DAG_DIR / "at-level-plans.yaml").read_text())
    assert doc["schedule"] == "CRON_TZ=Asia/Seoul 40 8 * * 1-5"
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    command = step["command"]
    assert "-m scripts.build_level_plans --commit" in command
    assert '"$(cat /root/at-run/deployed-digest)"' in command
    assert "--env-file /root/at-secrets/.env.api" in command
    assert "--rm --init" in command
    assert "--dry-run" not in command


def test_no_deploy_script_registers_the_dag() -> None:
    name = "at-level-plans"
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or path.suffix not in {".sh", ".py", ".yaml", ".yml"}:
            continue
        if DAG_DIR in path.parents:
            continue
        if name in path.read_text(errors="ignore") and path.parent != DAG_DIR:
            raise AssertionError(f"{path} registers or references {name}")

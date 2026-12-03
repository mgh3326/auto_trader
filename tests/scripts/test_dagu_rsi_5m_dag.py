"""hk 7901: static checks of the rsi_5m Dagu DAG copy (not registered)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-rsi-5m"
NAME = "at-rsi-5m.yaml"


def test_dag_schedule_entrypoint_and_pattern() -> None:
    doc = yaml.safe_load((ROOT / NAME).read_text())
    assert doc["schedule"] == [
        "CRON_TZ=Asia/Seoul 2-57/5 8-19 * * 1-5",
        "CRON_TZ=Asia/Seoul 2,7,12 20 * * 1-5",
    ]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    script = step["script"]
    assert "-m scripts.record_rsi_5m" in script
    assert "--commit" in script
    assert '"$(cat /root/at-run/deployed-digest)"' in script
    assert "--env-file /root/at-secrets/.env.api" in script
    assert "--rm --init" in script
    assert "$(TZ=Asia/Seoul date +%F)" in script
    assert step["timeout_sec"] < 300  # shorter than the 5 minute cadence
    assert "--dry-run" not in script
    assert "--symbols" not in script  # the stored-minutes universe is the default


def test_readme_says_copy_not_registered() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "등록되지 않는 복사본" in readme
    assert "등록하지 않는다" in readme
    assert NAME.removesuffix(".yaml") in readme
    assert {p.name for p in ROOT.glob("*.yaml")} == {NAME}


def test_dag_header_says_not_registered() -> None:
    assert "저장소가 등록하지 않는다" in (ROOT / NAME).read_text().splitlines()[0]

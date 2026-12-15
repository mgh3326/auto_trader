"""The Toss AI loader DAG is an unregistered copy running after the capture."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy/dagu/at-toss-ai-signals"


def test_dag_runs_the_loader_every_15_minutes_after_the_capture() -> None:
    dag = yaml.safe_load((DAG_DIR / "at-toss-ai-signals.yaml").read_text())
    assert dag["schedule"] == ["CRON_TZ=Asia/Seoul 7,22,37,52 * * * *"]
    assert dag["max_active_runs"] == 1
    assert dag["worker_selector"] == {"host": "pi"}
    (step,) = dag["steps"]
    assert "-m scripts.load_toss_ai_signals" in step["script"]
    assert "--commit" in step["script"]
    assert (
        "-v /var/lib/at-capture/toss-ai:/var/lib/at-capture/toss-ai:ro"
        in step["script"]
    )
    assert (
        "-v /var/lib/at-capture/toss-ai-state:/var/lib/at-capture/toss-ai-state"
        in step["script"]
    )
    assert (
        "--state-file /var/lib/at-capture/toss-ai-state/load_toss_ai_signals.json"
        in step["script"]
    )
    assert '"$(cat /root/at-run/deployed-digest)"' in step["script"]
    assert "--env-file /root/at-secrets/.env.api" in step["script"]
    assert "--rm --init" in step["script"]
    assert step["timeout_sec"] <= 600


def test_dag_is_documented_as_unregistered_copy() -> None:
    dag_text = (DAG_DIR / "at-toss-ai-signals.yaml").read_text()
    assert "UNREGISTERED" in dag_text

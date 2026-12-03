"""Static contract for the unregistered P4 evaluation-watch Dagu copy (hk 8361)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2] / "deploy/dagu/at-p4-evaluation-watch"
HOST_STATE_DIR = "/root/at-run/p4_evaluation_watch"


def _doc() -> dict:
    return yaml.safe_load((ROOT / "at-p4-evaluation-watch.yaml").read_text())


def test_p4_evaluation_watch_dagu_is_the_unregistered_copy() -> None:
    first_line = (ROOT / "at-p4-evaluation-watch.yaml").read_text().splitlines()[0]
    readme = (ROOT / "README.md").read_text()

    assert first_line.startswith("# Unregistered copy only")
    assert "not registered" in readme
    assert "design-session step" in readme


def test_p4_evaluation_watch_dagu_runs_every_five_minutes_on_pi() -> None:
    doc = _doc()

    assert doc["schedule"] == ["*/5 * * * *"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}


def test_p4_evaluation_watch_dagu_sets_the_gate_and_persists_state() -> None:
    (step,) = _doc()["steps"]
    command = step["command"]

    assert "-e P4_EVALUATION_WATCH_ALERT_ENABLED=true" in command
    assert f"install -d -o 10001 -g 10001 -m 0700 {HOST_STATE_DIR}" in command
    assert f"source={HOST_STATE_DIR},target=/app/tmp" in command
    assert "-m scripts.p4_evaluation_watch" in command
    assert "--state-file /app/tmp/state.json" in command
    assert "--database-url-env DATABASE_URL" in command

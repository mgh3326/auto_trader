"""Static check of the execution-ledger reconcile DAG copy (hk 7902).

KIS runs as two independent per-market steps so a US fetch error cannot stop
KR fills from booking. No Dagu, Docker or database is called.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DAG = ROOT / "deploy/dagu/at-batch2/at-batch2-execution-ledger-reconcile.yaml"


def _steps() -> dict[str, dict]:
    doc = yaml.safe_load(DAG.read_text())
    return {step["name"]: step for step in doc["steps"]}


def test_kis_runs_as_two_per_market_steps_and_upbit_is_unchanged() -> None:
    steps = _steps()
    assert list(steps) == ["kis-kr", "kis-us", "upbit"]
    for name, market in (("kis-kr", "kr"), ("kis-us", "us")):
        command = steps[name]["command"]
        for mode in ("--commit", "--dry-run"):
            assert (
                f"--broker kis --markets {market} --window-hours 24 {mode}" in command
            )
        assert "--markets kr,us" not in command
    upbit = steps["upbit"]["command"]
    assert "--broker upbit --window-hours 24 --commit" in upbit
    assert "--broker upbit --window-hours 24 --dry-run" in upbit
    assert "--markets" not in upbit


def test_steps_are_independent_and_failures_stay_visible() -> None:
    doc = yaml.safe_load(DAG.read_text())
    for step in doc["steps"]:
        # a failing step must not skip a sibling (no depends) nor be masked
        # as partial success (no continue_on).
        assert "depends" not in step, step["name"]
        assert "continue_on" not in step, step["name"]
        assert step["timeout_sec"] == 1200
    assert "logger -t at-dagu-batch" in doc["handler_on"]["failure"]["command"]


def test_commit_gating_is_unchanged() -> None:
    for name, step in _steps().items():
        command = step["command"]
        assert "grep -qixE 'EXECUTION_LEDGER_COMMIT_ENABLED=(true|1|yes|on)'" in command
        assert command.count("--commit") == 1, name
        assert command.count("--dry-run") == 1, name

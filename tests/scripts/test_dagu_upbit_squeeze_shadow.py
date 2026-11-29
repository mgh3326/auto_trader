from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2] / "deploy/dagu/at-upbit-squeeze-shadow"


def test_dag_runs_one_minute_after_each_utc_aligned_15m_close() -> None:
    dag = yaml.safe_load((ROOT / "at-upbit-squeeze-shadow.yaml").read_text())
    assert dag["schedule"] == ["CRON_TZ=Asia/Seoul 1,16,31,46 * * * *"]
    assert dag["max_active_runs"] == 1
    (step,) = dag["steps"]
    assert "-m scripts.upbit_squeeze_shadow" in step["script"]
    assert "--markets KRW-BTC,KRW-ETH,KRW-XRP --commit" in step["script"]
    assert '"$(cat /root/at-run/deployed-digest)"' in step["script"]
    assert step["timeout_sec"] < 900


def test_dag_copy_is_not_registered_by_this_repository() -> None:
    assert "unregistered" in (ROOT / "README.md").read_text()
    assert (
        "Unregistered Dagu copy" in (ROOT / "at-upbit-squeeze-shadow.yaml").read_text()
    )
    assert {path.name for path in ROOT.glob("*.yaml")} == {
        "at-upbit-squeeze-shadow.yaml"
    }

"""Static contract for the unregistered KR signals Dagu copy (hk 8600)."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-kr-signals"


def test_dag_runs_weekdays_after_the_daily_sync_and_is_not_registered() -> None:
    path = ROOT / "at-kr-signals.yaml"
    doc = yaml.safe_load(path.read_text())
    # 07:30 KST, after the 07:10 daily candle sync.
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul 30 7 * * 1-5"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    script = doc["steps"][0]["script"]
    assert "-m scripts.kr_signals" in script
    assert "--commit" in script
    # The session defaults to the previous KRX session: no hard-coded date.
    assert "--date" not in script
    header = path.read_text().splitlines()[0]
    assert "Unregistered copy" in header
    assert "does not register schedules" in header
    assert {item.name for item in ROOT.glob("*.yaml")} == {path.name}

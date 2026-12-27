"""Static contract for the unregistered KRX official daily Dagu copy (hk 6586)."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-krx-official-daily"


def test_dag_checks_five_recent_sessions_and_is_not_registered() -> None:
    path = ROOT / "at-krx-official-daily.yaml"
    doc = yaml.safe_load(path.read_text())
    assert doc["schedule"] == [
        "CRON_TZ=Asia/Seoul 30 8 * * 2-6",
        "CRON_TZ=Asia/Seoul 30 10 * * 2-6",
    ]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    script = doc["steps"][0]["script"]
    assert "scripts.collect_krx_official_daily --recent-sessions 5 --commit" in script
    assert doc["steps"][0]["timeout_sec"] == 900
    assert "--commit" in script
    assert '[ "$rc" -eq 4 ]' in script
    assert 'date +%H%M)" -lt 1030' in script
    defer = script.index('[ "$rc" -eq 4 ]')
    assert defer < script.index("exit 0", defer) < script.index('exit "$rc"', defer)
    header = path.read_text().splitlines()[0]
    assert "Dagu 복사본" in header
    assert "저장소가 등록하지 않는다" in header
    assert {item.name for item in ROOT.glob("*.yaml")} == {path.name}

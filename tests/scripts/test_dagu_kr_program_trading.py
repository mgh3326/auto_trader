"""Static contract for the unregistered KR program-trading Dagu copy (hk 8035)."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-kr-program-trading"


def test_copy_collects_both_periods_through_the_manual_cli_and_is_not_registered() -> (
    None
):
    path = ROOT / "at-kr-program-trading.yaml"
    doc = yaml.safe_load(path.read_text())
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul */15 8-20 * * 1-5"]
    assert doc["max_active_runs"] == 1
    script = doc["steps"][0]["script"]
    assert "scripts.collect_kr_program_trading --bizdate" in script
    assert "--commit" in script
    header = path.read_text().splitlines()[0]
    assert "Dagu 복사본" in header
    assert "저장소가 등록하지 않는다" in header
    assert {item.name for item in ROOT.glob("*.yaml")} == {path.name}

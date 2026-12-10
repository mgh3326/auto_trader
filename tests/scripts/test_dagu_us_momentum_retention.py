"""Static contract for the unregistered US mover retention Dagu copy (hk 8655)."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = (
    Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-us-momentum-retention"
)


def test_dag_thins_daily_outside_market_hours_and_is_not_registered() -> None:
    path = ROOT / "at-us-momentum-retention.yaml"
    doc = yaml.safe_load(path.read_text())
    assert doc["schedule"] == "CRON_TZ=Asia/Seoul 10 11 * * *"
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    script = step["script"]
    assert "-m scripts.prune_us_momentum_snapshots" in script
    assert "--database-url-env DATABASE_URL" in script
    assert "--commit" in script
    assert '"$(cat /root/at-run/deployed-digest)"' in script
    # The keep window is the script's own default; no override shortens it.
    assert "--keep-days" not in script
    header = path.read_text().splitlines()[0]
    assert "저장소가 등록하지 않는다" in header
    assert {item.name for item in ROOT.glob("*.yaml")} == {path.name}

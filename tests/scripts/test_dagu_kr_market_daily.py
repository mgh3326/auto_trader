"""Static contract for the unregistered KR market daily Dagu copy."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-kr-market-daily"


def test_dag_has_only_requested_weekday_runs_and_is_not_registered() -> None:
    path = ROOT / "at-kr-market-daily.yaml"
    doc = yaml.safe_load(path.read_text())
    assert doc["schedule"] == [
        "CRON_TZ=Asia/Seoul 40 15 * * 1-5",
        "CRON_TZ=Asia/Seoul 30 18 * * 1-5",
    ]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    script = doc["steps"][0]["script"]
    assert "scripts.collect_kr_market_daily --date" in script
    assert "--commit" in script
    header = path.read_text().splitlines()[0]
    assert "Dagu 복사본" in header
    assert "저장소가 등록하지 않는다" in header
    assert path.name in {item.name for item in ROOT.glob("*.yaml")}


def _load(name: str) -> tuple[dict, str]:
    path = ROOT / name
    return yaml.safe_load(path.read_text()), path.read_text()


def test_confirm_dag_runs_once_after_ten_kst_and_is_not_registered() -> None:
    doc, text = _load("at-kr-market-daily-confirm.yaml")
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul 5 10 * * 1-5"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    script = doc["steps"][0]["script"]
    assert "scripts.collect_kr_market_daily --mode confirm --commit" in script
    assert "--date" not in script  # the script defaults to the previous XKRX session
    header = text.splitlines()[0]
    assert "Dagu 복사본" in header and "저장소가 등록하지 않는다" in header


def test_intraday_dag_polls_every_two_minutes_from_0800_to_2000_kst() -> None:
    doc, text = _load("at-kr-market-daily-intraday.yaml")
    assert doc["schedule"] == [
        "CRON_TZ=Asia/Seoul */2 8-19 * * 1-5",
        "CRON_TZ=Asia/Seoul 0 20 * * 1-5",
    ]
    assert doc["max_active_runs"] == 1
    assert doc["steps"][0]["timeout_sec"] < 120  # a run must end before the next tick
    assert (
        "scripts.collect_kr_market_daily --mode intraday --commit"
        in (doc["steps"][0]["script"])
    )
    header = text.splitlines()[0]
    assert "Dagu 복사본" in header and "저장소가 등록하지 않는다" in header


def test_the_daily_copy_still_has_exactly_the_three_dag_files() -> None:
    assert {item.name for item in ROOT.glob("*.yaml")} == {
        "at-kr-market-daily.yaml",
        "at-kr-market-daily-confirm.yaml",
        "at-kr-market-daily-intraday.yaml",
    }

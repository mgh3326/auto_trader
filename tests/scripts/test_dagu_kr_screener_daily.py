"""Static checks for the KR screener/grades Dagu copy (dr-8708-1)."""

from pathlib import Path

import yaml

DAGU = Path(__file__).resolve().parents[2] / "deploy/dagu"


def _load(path: str) -> dict:
    return yaml.safe_load((DAGU / path).read_text())


def _second(schedule: str) -> int:
    _, minute, hour, *_ = schedule.split()
    return int(hour) * 3600 + int(minute) * 60


def test_screener_runs_after_official_daily_and_retries_past_its_fallback():
    dag = _load("at-kr-screener-daily/at-kr-screener-daily.yaml")
    official = _load("at-krx-official-daily/at-krx-official-daily.yaml")
    assert dag["worker_selector"] == {"host": "pi"}
    assert dag["max_active_runs"] == 1
    start = _second(dag["schedule"][0])
    assert start > _second(official["schedule"][0])
    screener = dag["steps"][0]
    last_retry = (
        start
        + screener["retry_policy"]["limit"] * screener["retry_policy"]["interval_sec"]
    )
    fallback_done = (
        _second(official["schedule"][-1]) + official["steps"][0]["timeout_sec"]
    )
    assert fallback_done < last_retry


def test_steps_pass_an_explicit_cutoff_and_commit():
    dag = _load("at-kr-screener-daily/at-kr-screener-daily.yaml")
    screener, grades = dag["steps"]
    assert "kr_screener run --all" in screener["script"]
    assert "kr_screener grades" in grades["script"]
    for step in (screener, grades):
        assert '--cutoff "$cutoff"' in step["script"]
        assert "--commit" in step["script"]
    assert grades["depends"] == ["screener"]


def test_temperature_does_not_share_the_kr_signals_slot():
    temperature = _load("at-kr-market-temperature/at-kr-market-temperature.yaml")
    signals = _load("at-kr-signals/at-kr-signals.yaml")
    assert temperature["schedule"] != signals["schedule"]

"""hk 7360: static checks of the US premarket forward Dagu copies (not registered)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = (
    Path(__file__).resolve().parents[2] / "deploy" / "dagu" / "at-us-premarket-forward"
)

EXPECTED = {
    "at-us-premarket-forward-pre.yaml": (
        "CRON_TZ=America/New_York 20 8 * * 1-5",
        "record --date",
        "--slot pre --commit",
    ),
    "at-us-premarket-forward-regular.yaml": (
        "CRON_TZ=America/New_York 55 9 * * 1-5",
        "record --date",
        "--slot regular --commit",
    ),
    "at-us-premarket-forward-post.yaml": (
        "CRON_TZ=America/New_York 25 16 * * 1-5",
        "record --date",
        "--slot post --commit",
    ),
    "at-us-premarket-forward-label.yaml": (
        "CRON_TZ=America/New_York 0 21 * * 1-5",
        "label --date",
        "--commit",
    ),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_dag_copy_is_unregistered_and_runs_the_cli(name: str) -> None:
    cron, command, flags = EXPECTED[name]
    raw = (ROOT / name).read_text()
    assert raw.startswith("# hk 7360"), "copy must state it is not registered"
    assert "저장소가 등록하지 않는다" in raw
    doc = yaml.safe_load(raw)
    assert doc["schedule"] == [cron]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    script = step["script"]
    assert "-m scripts.us_premarket_forward" in script
    if command.startswith("label"):
        assert "--days-back 5" in script
    assert command in script
    assert flags in script
    assert '"$(cat /root/at-run/deployed-digest)"' in script


def test_record_slots_run_twenty_minutes_after_their_decision_time() -> None:
    # The recorder reads only receipts no later than the decision time; running
    # twenty minutes after it: SETTLE_LAG, the gate that refuses earlier runs.
    decision_et = {
        "at-us-premarket-forward-pre.yaml": (8, 0),
        "at-us-premarket-forward-regular.yaml": (9, 35),
        "at-us-premarket-forward-post.yaml": (16, 5),
    }
    for name, (hour, minute) in decision_et.items():
        fields = yaml.safe_load((ROOT / name).read_text())["schedule"][0].split()
        minute_field, hour_field = fields[-5], fields[-4]  # skip the CRON_TZ= prefix
        expected = (hour, minute + 20)
        assert (int(hour_field), int(minute_field)) == expected, name

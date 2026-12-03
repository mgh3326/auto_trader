"""CLI surface of --level-plan-id for both live pilots (hk 8213)."""

import json

import pytest

from app.services.pilot_safety.level_plan_pick import LevelPlanRefused
from scripts import kis_live_p2_nxt as p2
from scripts import kis_us_daymarket_pilot as p6


def test_run_once_needs_exactly_one_of_symbol_or_plan_id():
    with pytest.raises(SystemExit):
        p6.parse_args(["run-once", "--symbol", "NVDA", "--level-plan-id", "9"])
    with pytest.raises(SystemExit):
        p6.parse_args(["run-once"])
    with pytest.raises(SystemExit):
        p2.parse_args(
            [
                "run-once",
                "--session",
                "nxt_pre",
                "--symbol",
                "005930",
                "--level-plan-id",
                "9",
            ]
        )
    with pytest.raises(SystemExit):
        p2.parse_args(["run-once", "--session", "nxt_pre"])


def test_p6_parses_the_plan_id_and_keeps_the_symbol_form():
    args = p6.parse_args(["run-once", "--level-plan-id", "9"])
    assert (args.level_plan_id, args.symbol) == (9, None)
    assert p6.parse_args(["run-once", "--symbol", "NVDA"]).level_plan_id is None


def test_p2_parses_the_plan_id_and_keeps_the_symbol_form():
    args = p2.parse_args(["run-once", "--session", "nxt_pre", "--level-plan-id", "9"])
    assert (args.level_plan_id, args.symbol) == (9, None)
    plain = p2.parse_args(["run-once", "--session", "nxt_pre", "--symbol", "005930"])
    assert plain.level_plan_id is None and plain.symbol == "005930"


def test_p2_passes_only_the_given_target_to_run_once(monkeypatch):
    seen = []

    async def fake_run_once(journal, **kwargs):
        seen.append(kwargs)
        return {"mode": "dry_run"}

    monkeypatch.setattr(p2, "run_once", fake_run_once)
    p2.main(["run-once", "--session", "nxt_pre", "--symbol", "005930"])
    p2.main(["run-once", "--session", "nxt_pre", "--level-plan-id", "9"])
    assert seen[0] == {
        "session": "nxt_pre",
        "symbol": "005930",
        "confirm": False,
    }
    assert seen[1] == {
        "session": "nxt_pre",
        "symbol": None,
        "confirm": False,
        "level_plan_id": 9,
    }


def test_p6_passes_only_the_given_target_to_run_once(monkeypatch):
    seen = []

    async def fake_run_once(journal, **kwargs):
        seen.append(kwargs)
        return {"mode": "dry_run"}

    monkeypatch.setattr(p6, "run_once", fake_run_once)
    p6.main(["run-once", "--symbol", "NVDA"])
    p6.main(["run-once", "--level-plan-id", "9"])
    assert seen[0] == {"symbol": "NVDA", "confirm": False}
    assert seen[1] == {"symbol": None, "confirm": False, "level_plan_id": 9}


@pytest.mark.parametrize("module", [p2, p6])
def test_a_refused_plan_prints_only_its_closed_reason(module, monkeypatch, capsys):
    async def refuse(args):
        raise LevelPlanRefused("plan_expired")

    monkeypatch.setattr(module, "execute", refuse)
    assert module.main(["kill"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "status": "blocked",
        "error_type": "LevelPlanRefused",
        "reason": "plan_expired",
    }

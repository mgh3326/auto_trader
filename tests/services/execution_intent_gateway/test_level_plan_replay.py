"""hk 8004 — the dry CLI replay (``scripts/level_plan_intent_replay.py``).

The replay is the operator-facing form of the proofs in
``test_level_plan_trigger.py``: the same issuer and gateway over in-memory stores.
These tests run it on the checked-in ``level-plans/v2`` example response.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import level_plan_intent_replay as cli

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "contracts/level-plans/v2/examples/active_kr.yaml"
REDUCE_EXAMPLE = ROOT / "contracts/level-plans/v2/examples/reduce_short_kr.yaml"
HOLD_EXAMPLES = (
    ROOT / "contracts/level-plans/v2/examples/long_horizon_hold.yaml",
    ROOT / "contracts/level-plans/v2/examples/hold_weak_basis_kr.yaml",
)
ACCOUNT = "acct_0123456789abcdef0123456789abcdef"
NOW = "2026-12-02T01:00:00+00:00"


def _run(
    capsys: pytest.CaptureFixture[str],
    *extra: str,
    events: Any = None,
    tmp: Path | None = None,
    plans: Path = EXAMPLE,
) -> tuple[int, dict[str, Any], str]:
    args = [
        "--plans",
        str(plans),
        "--account-ref",
        ACCOUNT,
        "--now",
        NOW,
        *extra,
    ]
    if events is not None:
        assert tmp is not None
        path = tmp / "events.yaml"
        path.write_text(yaml.safe_dump(events), encoding="utf-8")
        args += ["--events", str(path)]
    code = cli.main(args)
    captured = capsys.readouterr()
    report = json.loads(captured.out) if captured.out else {}
    return code, report, captured.err


def _gateway(step: dict[str, Any]) -> tuple[str, bool]:
    return step["gateway"]["status"], step["gateway"]["replayed"]


def test_the_default_replay_sends_one_order_for_a_duplicate_and_a_reconnect(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, report, _ = _run(capsys, "--expect-sends", "1")
    assert code == 0
    assert report["dry_run"] is True
    assert report["sends"] == {"place": 1}
    first, duplicate, reconnect, after, restate, restated, publish, old = report[
        "steps"
    ]
    assert (_gateway(first), _gateway(duplicate), _gateway(after)) == (
        ("accepted", False),
        ("accepted", True),
        ("accepted", True),
    )
    assert reconnect["do"] == "reconnect"
    # One intent, one journal key, whatever the event or the redelivery.
    assert {s["child_key"] for s in (first, duplicate, after)} == {first["child_key"]}
    assert first["issue"]["created"] is True and duplicate["issue"]["created"] is False
    assert [row["state"] for row in report["journal"]] == ["accepted"]
    assert report["intents"] == 1
    # A later batch restated the plan: a new row, the same version, the same intent.
    assert restate["do"] == "restate" and restate["plan_version"] == 3
    assert _gateway(restated) == ("accepted", True)
    assert restated["issue"]["created"] is False
    assert restated["child_key"] == first["child_key"]
    # A newer version was published; the old one issues nothing.
    assert publish["do"] == "publish" and publish["plan_version"] == 4
    assert old["issue"]["refused"] == "plan_version_stale"
    assert "gateway" not in old


def test_expecting_a_different_number_of_sends_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, report, err = _run(capsys, "--expect-sends", "2")
    assert code == 1 and report["sends"] == {"place": 1}
    assert "expected 2 order(s)" in err


def test_a_watch_row_and_an_unknown_plan_issue_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    events = [
        {"do": "trigger", "plan_id": 90002, "event_id": "e"},
        {"do": "trigger", "plan_id": 12345, "event_id": "e"},
    ]
    code, report, _ = _run(capsys, events=events, tmp=tmp_path)
    assert code == 0
    assert [s["issue"]["refused"] for s in report["steps"]] == [
        "row_not_active",
        "plan_not_found",
    ]
    assert report["sends"] == {} and report["journal"] == []


def test_a_working_order_is_cancelled_once_and_replaced_after_the_ledger_settles(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    events = [
        {"do": "trigger", "plan_id": 90001, "event_id": "e1"},
        {"do": "publish", "from_plan_id": 90001},
        {"do": "trigger", "plan_id": 90003, "event_id": "e2"},
        {"do": "trigger", "plan_id": 90003, "event_id": "e2"},
        {"do": "settle", "plan_id": 90001, "filled": 50},
        {"do": "trigger", "plan_id": 90003, "event_id": "e2"},
        {"do": "trigger", "plan_id": 90003, "event_id": "e2"},
    ]
    code, report, _ = _run(capsys, events=events, tmp=tmp_path)
    assert code == 0
    steps = report["steps"]
    # The old order is working: it is cancelled, nothing new is issued.
    assert steps[2]["issue"]["refused"] == "prior_order_working"
    assert len(steps[2]["issue"]["detail"]["cancels"]) == 1
    # The journal's accepted cancel does not settle it; the ledger does.
    assert steps[3]["issue"]["refused"] == "prior_intent_unsettled"
    # Settled with 50 filled: the replacement is the remainder, and sends once.
    assert steps[5]["issue"]["created"] is True
    assert _gateway(steps[5]) == ("accepted", False)
    assert _gateway(steps[6]) == ("accepted", True)
    assert report["sends"] == {"place": 2, "cancel": 1}
    assert report["intents"] == 2


@pytest.mark.parametrize(
    "extra",
    [["--now", "2026-12-02T10:00:00"], ["--now", "not-a-time"]],
)
def test_a_clock_without_an_offset_is_refused(
    capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    code = cli.main(
        ["--plans", str(EXAMPLE), "--account-ref", ACCOUNT, "--now", extra[1]]
    )
    assert code == 2
    assert "refused:" in capsys.readouterr().err


def test_unusable_inputs_exit_two(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    missing = tmp_path / "none.yaml"
    assert (
        cli.main(["--plans", str(missing), "--account-ref", ACCOUNT, "--now", NOW]) == 2
    )
    empty = tmp_path / "empty.yaml"
    empty.write_text("success: true\nmarket: kr\nplans: []\n", encoding="utf-8")
    assert (
        cli.main(["--plans", str(empty), "--account-ref", ACCOUNT, "--now", NOW]) == 2
    )
    bad_event = [{"do": "explode"}]
    assert _run(capsys, events=bad_event, tmp=tmp_path)[0] == 2


def test_the_replay_modules_reach_no_database_or_broker() -> None:
    forbidden = (
        "sqlalchemy",
        "app.core.db",
        "app.services.brokers",
        "app.mcp_server",
        "app.services.execution_ledger",
        "httpx",
        "redis",
    )
    for path in (
        ROOT / "app/services/execution_intent_gateway/level_plan_replay.py",
        ROOT / "scripts/level_plan_intent_replay.py",
    ):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            for name in names:
                assert not name.startswith(forbidden), f"{path.name}: {name}"


def _two_ranked_plans(tmp: Path) -> Path:
    """The example response with a second active plan that outranks the first."""
    response = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    first = next(p for p in response["plans"] if p["plan_id"] == 90001)
    better = {**first, "plan_id": 90010, "symbol": "654321", "scoring_rank": 1}
    response["plans"].append(better)
    path = tmp / "plans.yaml"
    path.write_text(yaml.safe_dump(response), encoding="utf-8")
    return path


def test_plans_triggering_together_are_funded_in_rank_order_from_the_cash(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    plans = _two_ranked_plans(tmp_path)
    events = [
        {"do": "trigger_batch", "plan_ids": [90001, 90010]},
        {"do": "trigger_batch", "plan_ids": [90001, 90010]},
        {"do": "cash", "krw": 5_000_000},
        {"do": "trigger_batch", "plan_ids": [90001, 90010]},
    ]
    events_path = tmp_path / "events.yaml"
    events_path.write_text(yaml.safe_dump(events), encoding="utf-8")
    code = cli.main(
        [
            "--plans",
            str(plans),
            "--account-ref",
            ACCOUNT,
            "--now",
            NOW,
            "--events",
            str(events_path),
            "--cash-krw",
            "2000000",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    first, again, _, later = report["steps"]
    funded, short = first["plans"]  # request order: 90001 (rank 3), 90010 (rank 1)
    assert short["plan_id"] == 90010 and short["issue"]["created"] is True
    assert funded["issue"]["refused"] == "not_funded"
    assert funded["issue"]["detail"]["reason"] == "insufficient_cash"
    # The same trigger again: the funded plan's intent is returned, the other still
    # does not fit (the first holds 1,500,000 of the 2,000,000).
    assert again["plans"][1]["issue"]["created"] is False
    assert again["plans"][0]["issue"]["refused"] == "not_funded"
    # More cash arrives: the plan that waited is funded.
    assert later["plans"][0]["issue"]["created"] is True
    assert report["intents"] == 2 and report["sends"] == {"place": 2}


def test_a_negative_cash_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, "--cash-krw", "-1")
    assert code == 2 and "--cash-krw" in err


# --- a reduce row (hk 8063) ----------------------------------------------------------------

_STOP_QUOTE = {"best_bid": 9650, "bid_depth": 10}


def _reduce(**fields: Any) -> dict[str, Any]:
    return {"do": "trigger", "plan_id": 90020, **fields}


def test_a_reduce_row_replays_to_one_send_in_pre_submit_mode_and_refuses_trigger_mode(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, report, _ = _run(capsys, "--expect-sends", "1", plans=REDUCE_EXAMPLE)
    assert code == 0 and report["sends"] == {"place": 1}
    first, duplicate, reconnect, after, other_way = report["steps"]
    # The resting take-profit: one intent, one key, one order of the sellable quantity
    # at the target, whatever the duplicate or the reconnect.
    assert (_gateway(first), _gateway(duplicate), _gateway(after)) == (
        ("accepted", False),
        ("accepted", True),
        ("accepted", True),
    )
    assert reconnect["do"] == "reconnect"
    assert {s["child_key"] for s in (first, duplicate, after)} == {first["child_key"]}
    assert first["child"] == {"quantity": 100, "limit_price_krw": 10_900}
    assert [row["state"] for row in report["journal"]] == ["accepted"]
    assert report["intents"] == 1
    # The same version delivered the other way is refused, and nothing was sent for it.
    assert other_way["issue"]["refused"] == "delivery_mode_conflict"
    assert other_way["issue"]["detail"]["version_delivery"] == "pre_submit"
    assert "gateway" not in other_way


def test_expecting_a_different_number_of_reduce_sends_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, report, err = _run(capsys, "--expect-sends", "2", plans=REDUCE_EXAMPLE)
    assert code == 1 and report["sends"] == {"place": 1}
    assert "expected 2 order(s)" in err


def test_a_trigger_delivered_version_sends_once_and_refuses_the_resting_take_profit(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fired = {"best_bid": 10_900, "bid_depth": 100}
    events = [
        _reduce(delivery="trigger", leg="target", quote=fired),
        _reduce(delivery="trigger", leg="target", quote=fired),
        {"do": "reconnect"},
        _reduce(delivery="trigger", leg="target", quote=fired),
        _reduce(delivery="pre_submit", leg="target"),
    ]
    code, report, _ = _run(
        capsys,
        "--expect-sends",
        "1",
        events=events,
        tmp=tmp_path,
        plans=REDUCE_EXAMPLE,
    )
    assert code == 0 and report["sends"] == {"place": 1}
    first, duplicate, _, after, other_way = report["steps"]
    assert (_gateway(first), _gateway(duplicate), _gateway(after)) == (
        ("accepted", False),
        ("accepted", True),
        ("accepted", True),
    )
    assert other_way["issue"]["refused"] == "delivery_mode_conflict"
    assert other_way["issue"]["detail"]["version_delivery"] == "trigger"


@pytest.mark.parametrize("example", HOLD_EXAMPLES, ids=lambda p: p.stem)
def test_a_hold_row_replays_to_no_issue_and_no_send(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, example: Path
) -> None:
    plan_id = yaml.safe_load(example.read_text())["plans"][0]["plan_id"]
    events = [
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "pre_submit",
            "leg": "target",
        },
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "trigger",
            "leg": "stop",
            "quote": _STOP_QUOTE,
        },
    ]
    code, report, _ = _run(
        capsys, "--expect-sends", "0", events=events, tmp=tmp_path, plans=example
    )
    assert code == 0
    assert [s["issue"]["refused"] for s in report["steps"]] == ["row_not_active"] * 2
    assert report["sends"] == {} and report["journal"] == [] and report["intents"] == 0


def test_the_stop_replaces_the_resting_take_profit_only_after_the_cancel_is_settled(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stop = _reduce(
        delivery="pre_submit",
        leg="stop",
        position=80,
        sellable=80,
        quote=_STOP_QUOTE,
    )
    events = [
        _reduce(delivery="pre_submit", leg="target"),
        {
            **stop,
            "sellable": 0,
        },  # the broker still holds the shares on the working order
        {**stop, "sellable": 0},
        {"do": "settle", "plan_id": 90020, "leg": "target", "filled": 40},
        stop,
        stop,
    ]
    code, report, _ = _run(
        capsys,
        "--expect-sends",
        "2",
        events=events,
        tmp=tmp_path,
        plans=REDUCE_EXAMPLE,
    )
    assert code == 0 and report["sends"] == {"place": 2, "cancel": 1}
    placed, cancelled, waiting, settled, replaced, replayed = report["steps"]
    assert _gateway(placed) == ("accepted", False)
    assert cancelled["issue"]["refused"] == "prior_order_working"
    assert len(cancelled["issue"]["detail"]["cancels"]) == 1
    assert "gateway" not in cancelled
    assert waiting["issue"]["refused"] == "prior_intent_unsettled"
    assert settled["do"] == "settle"
    # 100 planned, 40 already sold: the stop sells the remaining 60, at the bid.
    assert _gateway(replaced) == ("accepted", False)
    assert replaced["child"] == {"quantity": 60, "limit_price_krw": 9650}
    assert replaced["child_key"] != placed["child_key"]
    assert _gateway(replayed) == ("accepted", True)
    assert [row["action"] for row in report["journal"]] == [
        "submit",
        "cancel",
        "submit",
    ]


def test_a_stop_below_the_bounded_floor_is_priced_at_the_floor(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    events = [
        _reduce(
            delivery="trigger",
            leg="stop",
            quote={"best_bid": 9_000, "bid_depth": 10},
        )
    ]
    code, report, _ = _run(capsys, events=events, tmp=tmp_path, plans=REDUCE_EXAMPLE)
    assert code == 0 and report["sends"] == {"place": 1}
    assert report["steps"][0]["child"]["limit_price_krw"] == 9_610  # the floor


def test_a_stale_or_unfired_quote_sends_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    events = [
        _reduce(
            delivery="trigger",
            leg="stop",
            quote={**_STOP_QUOTE, "observed_at": "2026-12-02T00:59:50+00:00"},
        ),
        _reduce(delivery="trigger", leg="stop", quote={"best_bid": 10_000}),
        _reduce(delivery="trigger", leg="stop"),
    ]
    code, report, _ = _run(capsys, events=events, tmp=tmp_path, plans=REDUCE_EXAMPLE)
    assert code == 0
    assert [s["issue"]["refused"] for s in report["steps"]] == [
        "trigger_not_fired",
        "trigger_not_fired",
        "trigger_required",
    ]
    assert report["sends"] == {} and report["intents"] == 0

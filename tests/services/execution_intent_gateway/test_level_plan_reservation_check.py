"""hk 8061 — the read-only cash/reservation check, walked through a mock buy.

No database, no broker. The real issuer and the real hold arithmetic run over the
in-memory journal and ledger fakes; the broker's cash is a number the test sets the
way the broker would move it. What is proven at ``before_submit``, ``after_accept``,
``after_partial_fill`` and ``after_cancel``:

* the local reservation never counts one order twice — an intent moves from
  "unsent" to "open" without its hold growing, a fill leaves the hold, a confirmed
  cancel frees the rest;
* every hold line is exactly its unsent part plus its open part;
* the check reads only: no decision row, no intent, no lock, no order;
* the change between two snapshots puts the broker's cash beside the hold, so a
  broker that already debited an accepted order is visible as such.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.execution_intent_gateway.level_plan_reservation_check import (
    STATES,
    compare,
    take_snapshot,
)
from tests.services.execution_intent_gateway.level_plan_support import NOW
from tests.services.execution_intent_gateway.test_level_plan_funding import (
    COST,
    Round,
    plan,
)

pytestmark = pytest.mark.unit


async def _snap(r: Round, state: str) -> dict[str, Any]:
    r.cash.read_at = NOW
    snapshot = await take_snapshot(r.source, r.evidence, r.cash, state=state, now=NOW)
    return snapshot.as_dict()


def _assert_no_double_count(snapshot: dict[str, Any]) -> None:
    for line in snapshot["holds"]:
        assert line["amount_krw"] == line["unsent_krw"] + line["open_krw"]
        assert line["amount_krw"] <= COST  # one intent never holds more than it costs
    assert snapshot["reserved_krw"] == sum(h["amount_krw"] for h in snapshot["holds"])


@pytest.mark.asyncio
async def test_the_four_points_of_a_mock_buy_never_count_an_order_twice() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=2_000_000)
    (issued,) = await r.run(90001)
    events_before = list(r.events)

    # before submit: stored, nothing sent -> the whole notional is unsent
    before = await _snap(r, "before_submit")
    assert (before["cash_krw"], before["reserved_krw"], before["available_krw"]) == (
        2_000_000,
        COST,
        COST,
    )
    (line,) = before["holds"]
    assert (line["basis"], line["unsent_krw"], line["open_krw"]) == ("unsent", COST, 0)

    # after accept: the order is the broker's; the hold moved, it did not grow
    root = r.send(issued, "7001")
    r.evidence.working(root, "7001")
    r.cash.krw = 1_000_000  # this broker debits an accepted buy
    accepted = await _snap(r, "after_accept")
    (line,) = accepted["holds"]
    assert (line["basis"], line["unsent_krw"], line["open_krw"]) == ("open", 0, COST)
    assert accepted["reserved_krw"] == before["reserved_krw"]  # not 2 x COST

    # after a partial fill: the filled part leaves the hold
    r.evidence.working(root, "7001", filled=40)
    partial = await _snap(r, "after_partial_fill")
    (line,) = partial["holds"]
    assert (line["unsent_krw"], line["open_krw"]) == (0, 600_000)
    assert partial["reserved_krw"] == 600_000

    # after cancel: the ledger settled it; the broker credits the unfilled rest
    r.evidence.settled(root, "7001", filled=40)
    r.cash.krw = 1_600_000
    cancelled = await _snap(r, "after_cancel")
    assert cancelled["reserved_krw"] == 0
    assert cancelled["available_krw"] == 1_600_000

    for snapshot in (before, accepted, partial, cancelled):
        _assert_no_double_count(snapshot)
    # Read-only: the checks stored nothing, recorded nothing and took no lock.
    assert r.funded() == ["111111"]
    assert r.events[: len(events_before)] == events_before
    assert not [
        e for e in r.events[len(events_before) :] if e.startswith(("store:", "lock:"))
    ]
    assert len(r.recorder.entries) == 1


@pytest.mark.asyncio
async def test_a_broker_that_already_debited_an_accepted_order_shows_in_the_change() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=2_000_000)
    (issued,) = await r.run(90001)
    before = await _snap(r, "before_submit")
    root = r.send(issued, "7001")
    r.evidence.working(root, "7001")
    r.cash.krw = 1_000_000
    accepted = await _snap(r, "after_accept")

    change = compare(before, accepted)
    assert change == {
        "from": "before_submit",
        "to": "after_accept",
        "cash_delta": -COST,
        "reserved_delta": 0,
        # The same notional is in the broker's drop and in the hold: counted twice.
        "available_delta": -COST,
        "reading": "broker_cash_dropped",
    }


@pytest.mark.asyncio
async def test_a_broker_that_does_not_net_an_accepted_order_shows_no_cash_change() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=2_000_000)
    (issued,) = await r.run(90001)
    before = await _snap(r, "before_submit")
    root = r.send(issued, "7001")
    r.evidence.working(root, "7001")
    accepted = await _snap(r, "after_accept")  # cash untouched
    change = compare(before, accepted)
    assert (change["cash_delta"], change["available_delta"]) == (0, 0)
    assert change["reading"] == "broker_cash_unchanged"


@pytest.mark.asyncio
async def test_an_unknown_cash_is_never_zero_but_the_reservation_is_still_shown() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=2_000_000)
    await r.run(90001)
    r.cash.error = "cash_field_missing"
    snapshot = await _snap(r, "before_submit")
    assert snapshot["cash_krw"] is None and snapshot["available_krw"] is None
    assert snapshot["cash_reason"] == "cash_field_missing"
    assert snapshot["reserved_krw"] == COST
    change = compare(snapshot, snapshot)
    assert change["cash_delta"] is None and change["reading"] == "cash_unknown"


@pytest.mark.asyncio
async def test_a_superseded_unsent_intent_shows_as_released_in_the_check() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    await r.run(90001)
    r.table.add(symbol="111111", quantity=plan(1, "x").quantity)
    snapshot = await _snap(r, "before_submit")
    (line,) = snapshot["holds"]
    assert (line["amount_krw"], line["superseded"]) == (0, True)
    assert snapshot["reserved_krw"] == 0


@pytest.mark.asyncio
async def test_the_snapshot_refuses_an_unknown_state_and_a_naive_clock() -> None:
    r = Round(cash=1)
    with pytest.raises(ValueError, match="unknown state"):
        await take_snapshot(r.source, r.evidence, r.cash, state="whenever", now=NOW)
    with pytest.raises(ValueError, match="timezone-aware"):
        await take_snapshot(
            r.source,
            r.evidence,
            r.cash,
            state=STATES[0],
            now=NOW.replace(tzinfo=None),
        )


# --- the script --------------------------------------------------------------------


def test_the_script_takes_one_of_the_four_states_only() -> None:
    from scripts.level_plan_reservation_check import build_parser

    parser = build_parser()
    assert parser.parse_args(["--state", "after_cancel"]).state == "after_cancel"
    with pytest.raises(SystemExit):
        parser.parse_args(["--state", "during_lunch"])


def test_the_script_prints_the_change_and_refuses_to_overwrite(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import scripts.level_plan_reservation_check as script

    first = {
        "state": "before_submit",
        "cash_krw": 2_000_000,
        "reserved_krw": COST,
        "available_krw": COST,
    }
    second = {
        **first,
        "state": "after_accept",
        "cash_krw": 1_000_000,
        "available_krw": 0,
    }

    async def fake(state: str) -> dict[str, Any]:
        return second

    monkeypatch.setattr(script, "_snapshot", fake)
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps(first))
    out = tmp_path / "out.json"
    assert (
        script.main(
            ["--state", "after_accept", "--previous", str(previous), "--out", str(out)]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["change"]["cash_delta"] == -COST
    assert json.loads(out.read_text())["state"] == "after_accept"
    # An existing --out is never overwritten.
    assert script.main(["--state", "after_accept", "--out", str(out)]) == 2
    # An unreadable --previous is a usage error, not a snapshot.
    assert (
        script.main(["--state", "after_accept", "--previous", str(tmp_path / "no")])
        == 2
    )


def test_the_script_exits_1_when_the_cash_is_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import scripts.level_plan_reservation_check as script

    async def fake(state: str) -> dict[str, Any]:
        return {"state": state, "cash_krw": None, "reserved_krw": 0}

    monkeypatch.setattr(script, "_snapshot", fake)
    assert script.main(["--state", "before_submit"]) == 1
    capsys.readouterr()


def test_the_check_reaches_no_order_lock_or_write_surface() -> None:
    import ast
    from pathlib import Path

    for path in (
        "app/services/execution_intent_gateway/level_plan_reservation_check.py",
        "scripts/level_plan_reservation_check.py",
    ):
        tree = ast.parse(Path(path).read_text())
        names = {
            n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
        }
        assert not any("gateway.gateway" in m or "forwarder" in m for m in names)
        source = Path(path).read_text()
        for forbidden in ("store_intent", ".hold(", "recorder", "place_order"):
            assert forbidden not in source, (path, forbidden)

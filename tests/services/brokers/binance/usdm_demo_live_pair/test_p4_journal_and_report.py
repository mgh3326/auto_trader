from __future__ import annotations

import ast
import pathlib
from decimal import Decimal

import pytest

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    P4JournalError,
    action_from_events,
    actions_from_events,
    skipped_claim_keys,
)
from app.services.brokers.binance.usdm_demo_live_pair.report import (
    aggregate,
    group_live_positions,
    leg_view,
    pair_diff,
    slippage_bp,
)
from tests.services.brokers.binance.usdm_demo_live_pair.conftest import (
    ENTRY_KEY,
    EXIT_KEY,
    claim,
    filled_outcome,
    journal,
    refusal_outcome,
)

PKG = pathlib.Path("app/services/brokers/binance/usdm_demo_live_pair")


def test_terminal_live_action_is_mirrored_with_its_evidence() -> None:
    events = journal(
        (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome(avg="60010"))
    )
    [action] = actions_from_events(events)
    assert action.claim_key == ENTRY_KEY
    assert action.live_qty == Decimal("0.001")
    assert action.live_avg_price == Decimal("60010")
    assert action.limit_price == Decimal("60120")
    assert action.entry_key is None


def test_refused_and_unresolved_claims_are_not_mirrored() -> None:
    refused = journal((claim(ENTRY_KEY, "BUY", exit_order=False), refusal_outcome()))
    unresolved = journal((claim(ENTRY_KEY, "BUY", exit_order=False), None))
    assert actions_from_events(refused) == []
    assert actions_from_events(unresolved) == []


def test_exit_carries_its_entry_key_and_orders_oldest_first() -> None:
    events = journal(
        (
            claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
            filled_outcome(update_ms=1_764_464_500_000),
        ),
        (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()),
    )
    first, second = actions_from_events(events)
    assert first.claim_key == ENTRY_KEY
    assert second.claim_key == EXIT_KEY and second.entry_key == ENTRY_KEY


def test_malformed_outcome_identity_is_refused_not_guessed() -> None:
    bad = filled_outcome()
    bad["order_id"] = "7001"
    with pytest.raises(P4JournalError):
        action_from_events(claim(ENTRY_KEY, "BUY", exit_order=False), bad)


def test_pre_envelope_claim_is_refused_when_projected_alone() -> None:
    body = claim(ENTRY_KEY, "BUY", exit_order=False)
    del body["limit_price"]
    with pytest.raises(P4JournalError):
        action_from_events(body, filled_outcome())


def test_pre_envelope_claim_is_skipped_and_reported_not_fatal() -> None:
    old = claim(ENTRY_KEY, "BUY", exit_order=False)
    del old["limit_price"]
    events = journal(
        (old, filled_outcome()),
        (
            claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
            filled_outcome(),
        ),
    )
    assert [a.claim_key for a in actions_from_events(events)] == [EXIT_KEY]
    assert skipped_claim_keys(events) == [ENTRY_KEY]


def test_slippage_is_cost_positive_for_both_sides() -> None:
    assert slippage_bp("BUY", Decimal("100"), Decimal("100.1")) == Decimal(10)
    assert slippage_bp("SELL", Decimal("100"), Decimal("99.9")) == Decimal(10)
    assert slippage_bp("BUY", Decimal("100"), None) is None
    assert slippage_bp("BUY", None, Decimal("100")) is None


def test_unknown_on_either_side_makes_that_diff_unknown() -> None:
    live = leg_view(
        side="BUY",
        status="FILLED",
        reference=Decimal("100"),
        qty=Decimal(1),
        avg_price=Decimal("100.5"),
        fee=None,
        realized_pnl=Decimal(0),
    )
    demo = leg_view(
        side="BUY",
        status="FILLED",
        reference=Decimal("100"),
        qty=Decimal(1),
        avg_price=Decimal("100.2"),
        fee=Decimal("0.02"),
        realized_pnl=Decimal(0),
    )
    diff = pair_diff(live, demo)
    assert diff["fee_diff"] is None
    assert diff["slippage_diff_bp"] == Decimal(-30)
    assert diff["pnl_diff"] == Decimal(0)


def test_aggregates_count_only_pairs_known_on_both_sides() -> None:
    rows = [
        {"slippage_diff_bp": Decimal(2), "fee_diff": None, "pnl_diff": Decimal(1)},
        {"slippage_diff_bp": Decimal(4), "fee_diff": Decimal("0.01"), "pnl_diff": None},
        {"slippage_diff_bp": None, "fee_diff": Decimal("0.03"), "pnl_diff": Decimal(3)},
    ]
    report = aggregate(rows)
    assert report["slippage_diff_bp"] == {"n": 2, "mean": "3", "median": "3"}
    assert report["fee_diff"] == {"n": 2, "mean": "0.02", "median": "0.02"}
    assert report["pnl_diff"] == {"n": 2, "mean": "2", "median": "2"}
    assert aggregate([]) == {
        "slippage_diff_bp": {"n": 0, "mean": None, "median": None},
        "fee_diff": {"n": 0, "mean": None, "median": None},
        "pnl_diff": {"n": 0, "mean": None, "median": None},
    }


def test_holding_windows_group_exits_under_their_entry() -> None:
    entry = actions_from_events(
        journal((claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()))
    )[0]
    exit_action = actions_from_events(
        journal(
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(update_ms=1_764_464_500_000),
            )
        )
    )[0]
    [group] = group_live_positions([entry, exit_action])
    assert [item.claim_key for item in group] == [ENTRY_KEY, EXIT_KEY]


def test_static_boundary_no_writes_and_no_order_send_in_the_package() -> None:
    """The shadow may read the P4 journal but never write it or send from the live account."""
    forbidden_imports = ("usdm_live_pilot.journal", "usdm_live_pilot.receipts")
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not any(
                    node.module.endswith(item) for item in forbidden_imports
                ), path
    source = "\n".join(p.read_text(encoding="utf-8") for p in PKG.glob("*.py"))
    assert "INSERT INTO review.binance_usdm_pilot_events" not in source
    assert "UPDATE review.binance_usdm_pilot_events" not in source
    live_income = (PKG / "live_income.py").read_text(encoding="utf-8")
    assert "submit_order" not in live_income and "/fapi/v1/order" not in live_income

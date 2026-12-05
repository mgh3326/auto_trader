"""Why a path did not run, and what would let it run next session (hk 8468)."""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.services import kis_live_p2_dispatch, upbit_execution_pilot
from app.services.candidate_outcomes import paths, records, rules
from app.services.execution_intent_gateway import (
    gateway,
    kis_mock_forwarder,
    live_authority,
)
from app.services.level_plan_mock_executor import constants as mock_constants
from app.services.level_plans import vocabulary
from tests.services.candidate_outcomes import _fixtures as fx

ALL_ON = dict.fromkeys(paths.gate_snapshot(), True)
ALL_OFF = dict.fromkeys(paths.gate_snapshot(), False)
LIVE = {"level_plan.level-plan-v2-rule-1"}
NOT_TOUCHED = {812: rules.Touch("not_touched")}
NOW = fx.DAY + timedelta(hours=3)


def block(plan, *, row=None, gates=ALL_ON, live=LIVE, at=NOW, touches=NOT_TOUCHED):
    row = row or fx.candidate()
    verdict = fx.classify([plan], touches=touches, row=row, evaluated_at=at)
    return paths.not_run(
        row, verdict, evaluated_at=at, gates=gates, live_strategies=live
    )


def reason(found):
    return found.reason, found.next_condition, found.basis


def test_gates_off_are_named_without_values():
    found = block(
        fx.plan(mock_only=False, account_type="live"), gates=ALL_OFF, live=set()
    )
    assert reason(found) == ("gate_off", "gates_enabled", "evaluator_environment")
    assert found.detail == [
        "e1:kis_live:EXECUTION_INTENT_GATEWAY_ENABLED",
        "e1:kis_live:EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED",
        "e1:kis_live:EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED",
        "e1:kis_live:strategy_registry_not_live:level_plan.level-plan-v2-rule-1",
    ]


def test_a_live_us_buy_plan_waits_on_the_toss_intent_switches():
    row = fx.candidate(market="us", symbol="AAPL")
    plan = fx.plan(symbol="AAPL", mock_only=False, account_type="live")
    at = datetime(2026, 12, 2, 20, tzinfo=UTC)
    found = block(plan, row=row, gates=ALL_OFF, live=set(), at=at)
    assert found.reason == "gate_off"
    assert "e1:toss_live:EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED" in found.detail


def test_an_unlisted_mock_plan_needs_the_watchlist():
    row = fx.candidate(market="upbit", symbol="KRW-BTC")
    plan = fx.plan(symbol="KRW-BTC", rationale_codes=("mock_unlisted_candidate",))
    found = block(plan, row=row)
    assert reason(found) == (
        "watchlist_missing",
        "symbol_added_to_watchlist",
        "plan_row",
    )


@pytest.mark.parametrize(
    ("market", "symbol", "side"),
    [
        ("us", "AAPL", "reduce"),
        ("upbit", "KRW-XRP", "buy"),
        ("kr_nxt", "123456", "buy"),
    ],
)
def test_a_plan_no_order_path_can_act_on(market, symbol, side):
    row = fx.candidate(
        market=market, symbol=symbol, board="sell" if side == "reduce" else "buy"
    )
    at = datetime(2026, 12, 2, 20, tzinfo=UTC)
    found = block(fx.plan(symbol=symbol, side=side, mock_only=False), row=row, at=at)
    assert reason(found) == ("no_live_path", "live_order_path_exists", "plan_row")


def test_a_closed_market_since_the_plan_is_session_closed():
    # Saturday 2026-12-05.
    saturday = datetime(2026, 12, 5, 1, tzinfo=UTC)
    plan = fx.plan(batch_cutoff_at=saturday, valid_until=saturday + timedelta(days=5))
    found = block(plan, at=saturday + timedelta(hours=5))
    assert reason(found) == ("session_closed", "session_opens", "session_calendar")


def test_a_runnable_path_waiting_for_price_and_an_expired_one():
    waiting = block(fx.plan())
    assert reason(waiting) == (
        "condition_not_reached",
        "price_reaches_trigger",
        "stored_evidence",
    )
    expired = block(fx.plan(), at=fx.VALID_UNTIL)
    assert expired.next_condition == "new_plan_needed"
    touched = block(fx.plan(), touches={812: rules.Touch("touched", fx.DAY)})
    assert reason(touched)[:2] == ("no_order_recorded", "order_path_runs_in_session")


def test_no_plan_hold_and_refusal_blocks():
    row = fx.candidate()
    verdict = fx.classify(row=row, batch_exists=False)
    found = paths.not_run(
        row, verdict, evaluated_at=NOW, gates=ALL_ON, live_strategies=LIVE
    )
    assert reason(found)[:2] == ("no_plan_batch", "level_plan_batch_built")
    hold = fx.plan(state="watch", side="reduce", reason_code="long_horizon_hold")
    held = block(hold, row=fx.candidate(board="sell"))
    assert reason(held)[:2] == ("hold_decision", "position_exit_decision")
    refused = fx.e1({"state": "refused", "refusal_reason": "kill_frozen"})
    verdict = fx.classify([fx.plan()], [refused])
    found = paths.not_run(
        row, verdict, evaluated_at=NOW, gates=ALL_ON, live_strategies=LIVE
    )
    assert (found.reason, found.detail) == ("order_refused", ["kill_frozen"])


def test_a_sent_order_or_unreadable_evidence_has_no_run_block():
    row = fx.candidate()
    sent = fx.classify([fx.plan()], [fx.e1(ledger=fx.mock_ledger())])
    unread = fx.classify([fx.plan()], sources_ok=False)
    for verdict in (sent, unread):
        found = paths.not_run(
            row, verdict, evaluated_at=NOW, gates=ALL_OFF, live_strategies=None
        )
        assert found is None


def test_mirrored_names_match_their_owners():
    assert paths.UPBIT_P1_MARKETS == upbit_execution_pilot.MARKETS
    assert paths.UPBIT_P1_END == upbit_execution_pilot.END
    assert paths.UPBIT_P1 == upbit_execution_pilot.ENABLE
    assert paths.P2_NXT == kis_live_p2_dispatch.GATE
    assert paths.MOCK_EXECUTOR == mock_constants.GATE_ENV
    assert records.COMPARISON_ARMS == (
        mock_constants.PRICE_ONLY,
        *mock_constants.ENTRY_STYLES,
    )
    assert paths.GATEWAY == gateway.GATEWAY_ENABLED_ENV
    assert paths.GATEWAY_KIS_LIVE == live_authority.KIS_LIVE_ENABLED_ENV
    assert paths.GATEWAY_TOSS_US == live_authority.TOSS_LIVE_US_ENABLED_ENV
    assert records.E1_CORRELATION_PREFIX == kis_mock_forwarder.ORDER_CORRELATION_PREFIX
    assert paths.UNLISTED_RATIONALE in vocabulary.RATIONALE_CODES


ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app/services/candidate_outcomes"


def test_the_package_reads_and_never_orders():
    forbidden = (
        "app.services.brokers",
        "app.services.order_proposals",
        "app.services.execution_intent_gateway",
        "app.mcp_server",
        "app.services.upbit_execution_pilot",
    )
    for path in PACKAGE.glob("*.py"):
        source = path.read_text()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(forbidden), path.name
        upper = source.upper()
        for statement in ("INSERT INTO", "DELETE FROM", ".COMMIT(", "SESSION.ADD("):
            assert statement not in upper, (path.name, statement)
    outcomes = (ROOT / "app/services/level_plans/outcomes.py").read_text()
    assert "candidate_outcomes" not in outcomes

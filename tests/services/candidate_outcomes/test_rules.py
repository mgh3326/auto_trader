"""One closed outcome per candidate, one test per class (hk 8468)."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.services.candidate_outcomes import records, rules
from tests.services.candidate_outcomes import _fixtures as fx

NOT_TOUCHED = {812: rules.Touch("not_touched")}
TOUCHED = {812: rules.Touch("touched", fx.DAY + timedelta(minutes=1))}


@pytest.mark.parametrize(
    ("row", "batch", "planned", "reason", "final"),
    [
        (fx.candidate(), True, False, "not_selected_for_plan", True),
        (fx.candidate(), False, False, "no_plan_batch", False),
        (fx.candidate(rank=None), True, False, "scoring_row_unranked", True),
        (fx.candidate(board="sell"), True, True, "plan_built_from_other_row", True),
    ],
)
def test_plan_absent_is_no_plan(row, batch, planned, reason, final):
    verdict = fx.classify(row=row, batch_exists=batch, symbol_planned=planned)
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        "no_plan",
        reason,
        final,
    )
    assert verdict.evidence.source == "scoring_run"
    assert rules.fill_facts(row, verdict) is None


def test_a_watch_plan_is_no_plan_with_the_plan_row_as_evidence():
    watch = fx.plan(state="watch", reason_code="scoring_run_excluded")
    verdict = fx.classify([watch])
    assert (verdict.outcome, verdict.reason) == ("no_plan", "plan_watch")
    assert (verdict.evidence.ref, verdict.evidence.reason) == (
        "level_plans:812",
        "scoring_run_excluded",
    )


def test_a_hold_row_is_held():
    hold = fx.plan(state="watch", side="reduce", reason_code="long_horizon_hold")
    verdict = fx.classify([hold], row=fx.candidate(board="sell", rank=None))
    assert (verdict.outcome, verdict.final) == ("held", True)
    assert verdict.evidence.ref == "level_plans:812"


@pytest.mark.parametrize(
    ("evaluated_at", "reason", "final"),
    [
        (fx.DAY + timedelta(hours=3), "window_open", False),
        (fx.VALID_UNTIL, "window_expired", True),
    ],
)
def test_an_untriggered_plan_is_condition_not_met(evaluated_at, reason, final):
    verdict = fx.classify([fx.plan()], touches=NOT_TOUCHED, evaluated_at=evaluated_at)
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        "condition_not_met",
        reason,
        final,
    )


def test_a_touched_price_without_an_order_stays_unfilled():
    verdict = fx.classify([fx.plan()], touches=TOUCHED)
    assert (verdict.outcome, verdict.reason) == ("unfilled", "touched_without_order")
    assert verdict.touch.touched_at == fx.DAY + timedelta(minutes=1)
    assert rules.fill_facts(fx.candidate(), verdict) is None


def test_a_touched_price_never_turns_a_sent_order_into_a_fill():
    order = fx.e1(ledger=fx.mock_ledger())
    verdict = fx.classify([fx.plan()], [order], TOUCHED)
    assert (verdict.outcome, verdict.reason) == ("unfilled", "order_working")
    assert rules.fill_facts(fx.candidate(), verdict) is None


def test_unproven_minutes_leave_the_outcome_null():
    gap = {812: rules.Touch("undetermined", reason="collection_gap")}
    verdict = fx.classify([fx.plan()], touches=gap)
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        None,
        "collection_gap",
        False,
    )


def test_a_gateway_refusal_is_order_refused():
    order = fx.e1(
        {"state": "refused", "refusal_reason": "budget_cap", "broker_order_id": None}
    )
    verdict = fx.classify([fx.plan()], [order])
    assert (verdict.outcome, verdict.reason) == (
        "order_refused",
        "refused_before_send",
    )
    assert (verdict.evidence.ref, verdict.evidence.reason) == (
        "execution_child_requests:7",
        "budget_cap",
    )
    stamps = rules.timestamps(fx.candidate(), verdict, None)
    assert stamps.order_sent_at is None
    assert stamps.missing["order_sent_at"] == "no_order_sent"


def test_a_broker_rejection_is_order_refused():
    order = fx.e1(ledger=fx.mock_ledger(status="rejected", lifecycle_state="failed"))
    verdict = fx.classify([fx.plan()], [order])
    assert (verdict.outcome, verdict.reason) == ("order_refused", "rejected_by_venue")


@pytest.mark.parametrize(
    ("state", "ledger", "reason", "final"),
    [
        ("accepted", fx.mock_ledger(), "order_working", False),
        ("uncertain", None, "send_unresolved", False),
        (
            "accepted",
            fx.mock_ledger(
                lifecycle_state="cancelled",
                last_reconcile_detail={"broker_cancel_confirmed": True},
            ),
            "order_closed_unfilled",
            True,
        ),
    ],
)
def test_a_sent_order_without_fill_evidence_is_unfilled(state, ledger, reason, final):
    verdict = fx.classify([fx.plan()], [fx.e1({"state": state}, ledger)])
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        "unfilled",
        reason,
        final,
    )


def test_a_partial_fill():
    order = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="pending"), fills=[fx.execution(4)]
    )
    verdict = fx.classify([fx.plan()], [order])
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        "partially_filled",
        "order_working",
        False,
    )
    fill = rules.fill_facts(fx.candidate(), verdict)
    assert (fill.block.quantity, fill.block.order_quantity) == (4, 10)


def test_a_full_fill_is_measured_from_the_fill_not_the_plan():
    order = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="fill"),
        fills=[fx.execution(10, fee_basis="broker_reported", fee_amount=Decimal(15))],
    )
    verdict = fx.classify([fx.plan()], [order])
    assert (verdict.outcome, verdict.reason, verdict.final) == (
        "filled",
        "full_quantity",
        True,
    )
    fill = rules.fill_facts(fx.candidate(), verdict)
    # Bought at 10,050 against the 10,000 buy limit: 50 bp above plan.
    assert fill.block.price == 10050
    assert fill.block.fill_vs_plan_bps == Decimal("50.0000")
    assert (fill.block.cost.basis, fill.block.cost.amount) == ("recorded", 15)
    assert (fill.at, fill.basis) == (fx.FILLED, "broker_fill_time")


def test_a_missing_broker_fee_is_estimated_and_labelled():
    order = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="fill"), fills=[fx.execution(10)]
    )
    verdict = fx.classify([fx.plan()], [order])
    cost = rules.fill_facts(fx.candidate(), verdict).block.cost
    # 10 x 10,050 x 12.5 bp (half of the 25 bp KR round trip).
    assert (cost.basis, cost.model_bps, cost.amount) == (
        "estimated",
        Decimal("12.5"),
        Decimal("125.6250"),
    )


def test_a_claimed_fill_without_ledger_quantity_is_not_called_unfilled():
    order = fx.e1(ledger=fx.mock_ledger(lifecycle_state="fill"))
    verdict = fx.classify([fx.plan()], [order])
    assert (verdict.outcome, verdict.reason) == (None, "fill_quantity_unproven")


def test_the_five_timestamps_are_distinct_fields():
    order = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="fill"), fills=[fx.execution(10)]
    )
    verdict = fx.classify([fx.plan()], [order])
    stamps = rules.timestamps(
        fx.candidate(), verdict, rules.fill_facts(fx.candidate(), verdict)
    )
    assert [
        stamps.market_event_at,
        stamps.first_received_at,
        stamps.decided_at,
        stamps.order_sent_at,
        stamps.filled_at,
    ] == [fx.EVENT, fx.RECEIVED, fx.ISSUED, fx.SENT, fx.FILLED]
    assert (stamps.decision_basis, stamps.order_sent_basis) == (
        "execution_intent",
        "child_journal",
    )
    assert stamps.missing == {}


def test_an_unreadable_source_never_reads_as_unfilled():
    order = fx.e1(ledger=fx.mock_ledger())
    for found, touches in (([order], {}), ([], NOT_TOUCHED)):
        verdict = fx.classify([fx.plan()], found, touches, sources_ok=False)
        assert (verdict.outcome, verdict.reason) == (None, "order_evidence_unavailable")
    proven = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="fill"), fills=[fx.execution(10)]
    )
    assert fx.classify([fx.plan()], [proven], sources_ok=False).outcome == "filled"


def test_orders_bind_by_plan_id_and_not_before_the_plan_cutoff():
    other = fx.e1({"level_plan_id": 999}, fx.mock_ledger())
    early = fx.e1({"requested_at": fx.CUTOFF - timedelta(minutes=1)}, fx.mock_ledger())
    for order in (other, early):
        verdict = fx.classify([fx.plan()], [order], NOT_TOUCHED)
        assert verdict.outcome == "condition_not_met"
    restated = fx.plan(sibling_ids=frozenset({812, 999}))
    verdict = fx.classify([restated], [other], NOT_TOUCHED)
    assert (verdict.outcome, verdict.evidence.plan_id) == ("unfilled", 999)


def test_live_evidence_outranks_a_mock_fill():
    mock = fx.e1(
        ledger=fx.mock_ledger(lifecycle_state="fill"), fills=[fx.execution(10)]
    )
    live = fx.e1(
        {
            "account": "kis_live",
            "child_id": 8,
            "state": "refused",
            "broker_order_id": None,
        }
    )
    verdict = fx.classify([fx.plan()], [mock, live])
    assert (verdict.outcome, verdict.evidence.account_class) == (
        "order_refused",
        "live",
    )
    assert len(verdict.order_rows) == 2


def test_a_planned_journal_leg_that_was_never_sent_is_not_an_order():
    leg = records.mock_record(
        {
            "id": 1,
            "strategy_id": "level_plan.x",
            "venue": "kis_mock",
            "side": "buy",
            "status": "planned",
            "qty": Decimal(10),
            "entry_price": None,
            "opened_at": None,
            "meta": {"plan_id": "812"},
        },
        None,
    )
    verdict = fx.classify([fx.plan()], [leg], NOT_TOUCHED)
    assert verdict.outcome == "condition_not_met"
    assert [row.state for row in verdict.order_rows] == ["planned"]


def test_a_p1_pilot_buy_is_read_from_its_journal():
    claim = {
        "kind": "claim",
        "key": "k1",
        "side": "buy",
        "level_plan_id": 812,
        "quantity": "0.5",
        "at": "2026-12-01T01:00:00+00:00",
    }
    sent = {"kind": "send_entered", "key": "k1", "at": "2026-12-01T01:00:01+00:00"}
    done = {
        "kind": "terminal",
        "key": "k1",
        "state": "done",
        "quantity": "0.5",
        "funds": "50000",
        "fee": "25",
        "trades": [{"created_at": "2026-12-01T01:00:05+00:00"}],
    }
    (record,) = records.upbit_pilot_records([(1, claim), (2, sent), (3, done)])
    assert (record.filled_qty, record.price, record.fee) == (
        Decimal("0.5"),
        Decimal(100000),
        Decimal(25),
    )
    assert record.fill_time_basis == "broker_fill_time"
    (unresolved,) = records.upbit_pilot_records([(1, claim), (2, sent)])
    assert unresolved.sent and unresolved.unresolved and unresolved.filled_qty == 0


def test_an_intent_without_a_submit_still_dates_the_decision():
    issued = fx.e1({"child_id": None, "state": None, "requested_at": None})
    verdict = fx.classify([fx.plan()], [issued])
    found = rules.timestamps(fx.candidate(), verdict, None)
    assert (found.decided_at, found.decision_basis) == (fx.ISSUED, "execution_intent")
    assert found.order_sent_at is None


def test_the_fill_block_shows_the_quantity_the_class_was_judged_against():
    def attempt(ref, quantity, filled):
        return records.OrderRecord(
            source="execution_child_request",
            ref=ref,
            path="e1:kis_mock",
            account_class="mock",
            side="buy",
            plan_id=812,
            state="accepted",
            sent=True,
            terminal=True,
            order_qty=Decimal(quantity),
            filled_qty=Decimal(filled),
            at=fx.SENT,
        )

    verdict = fx.classify([fx.plan()], [attempt("a", 10, 0), attempt("b", 4, 4)])
    block = rules.fill_facts(fx.candidate(), verdict).block
    assert verdict.outcome == "partially_filled"
    assert (block.quantity, block.order_quantity) == (Decimal(4), Decimal(10))


@pytest.mark.parametrize("arm", ["price_only", "recovery_cross", "bar_retest"])
def test_a_filled_comparison_book_does_not_outrank_the_default_arm(arm):
    def leg(ident, name):
        row = {
            "id": ident,
            "strategy_id": f"level_plan.v1.{name}",
            "venue": "alpaca_paper",
            "symbol": "123456",
            "side": "buy",
            "qty": Decimal(10),
            "status": "filled",
            "opened_at": fx.FILLED,
            "entry_price": Decimal(10000),
            "meta": {
                "plan_id": "812",
                "arm": name,
                "filled_qty": "10",
                "recorded_at": fx.SENT.isoformat(),
            },
        }
        return records.mock_record(row, None)

    verdict = fx.classify([fx.plan()], [leg(1, arm), leg(2, "full_score")])
    assert (verdict.outcome, verdict.evidence.ref) == (
        "filled",
        "mock_strategy_orders:2",
    )

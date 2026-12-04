"""Rows shaped like the candidate-outcome readers return them (synthetic)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from app.services.candidate_outcomes import records, rules

RUN_ID = UUID("11111111-1111-4111-8111-111111111111")
#: 2026-12-01 (a Tuesday XKRX session); 01:00 UTC is 10:00 KST.
DAY = datetime(2026, 12, 1, 1, tzinfo=UTC)
EVENT = datetime(2026, 11, 30, 6, 30, tzinfo=UTC)
RECEIVED = datetime(2026, 11, 30, 11, tzinfo=UTC)
CUTOFF = DAY - timedelta(hours=2)
ISSUED = DAY + timedelta(minutes=2)
SENT = DAY + timedelta(minutes=3)
FILLED = DAY + timedelta(minutes=5, seconds=30)
VALID_UNTIL = DAY + timedelta(days=5)


def candidate(**changes):
    base = {
        "scoring_run_id": RUN_ID,
        "board": "buy",
        "symbol": "123456",
        "row_kind": None,
        "rank": 3,
        "market": "kr",
        "session_date": date(2026, 12, 1),
        "run_session": "pre_regular",
        "run_cutoff_at": CUTOFF,
        "market_event_at": EVENT,
        "first_received_at": RECEIVED,
    }
    base.update(changes)
    return rules.Candidate(**base)


def plan(**changes):
    base = {
        "plan_id": 812,
        "batch_id": 41,
        "plan_version": 1,
        "symbol": "123456",
        "state": "active",
        "side": "buy",
        "account_type": "mock",
        "account": None,
        "reason_code": None,
        "mock_only": True,
        "valid_until": VALID_UNTIL,
        "buy_limit_price": Decimal(10000),
        "sell_target_price": Decimal(11000),
        "stop_price": Decimal(9500),
        "quantity": Decimal(10),
        "rule_version": "level-plan-v2-rule-1",
        "rationale_codes": (),
        "scoring_row_kind": None,
        "batch_observed_at": DAY - timedelta(hours=1),
        "batch_cutoff_at": CUTOFF,
        "sibling_ids": frozenset({812}),
    }
    base.update(changes)
    return rules.PlanFact(**base)


def child(**changes):
    base = {
        "intent_id": "intent-1",
        "account": "kis_mock",
        "side": "buy",
        "symbol": "123456",
        "level_plan_id": 812,
        "level_plan_leg": None,
        "issued_at": ISSUED,
        "child_id": 7,
        "action": "submit",
        "state": "accepted",
        "refusal_reason": None,
        "broker_order_id": "0000012345",
        "idempotency_key": "lps:intent-1",
        "quantity": Decimal(10),
        "requested_at": SENT,
    }
    base.update(changes)
    return base


def mock_ledger(**changes):
    base = {
        "correlation_id": "intent-gateway:lps:intent-1",
        "order_no": "0000012345",
        "status": "accepted",
        "lifecycle_state": "accepted",
        "response_code": "0",
        "last_reconcile_detail": None,
        "reconciled_at": None,
    }
    base.update(changes)
    return base


def execution(quantity, price="10050", **changes):
    base = {
        "broker": "kis",
        "account_mode": "mock",
        "instrument_type": "equity_kr",
        "symbol": "123456",
        "side": "buy",
        "broker_order_id": "12345",
        "currency": "KRW",
        "filled_at": FILLED,
        "filled_at_basis": "broker_fill_time",
        "filled_qty": Decimal(quantity),
        "filled_price": Decimal(price),
        "fee_basis": "not_provided",
        "fee_amount": Decimal(0),
        "fee_currency": "KRW",
        "tax_amount": None,
        "source": "reconciler",
    }
    base.update(changes)
    return SimpleNamespace(**base)


def e1(child_changes=None, ledger=None, fills=()):
    return records.e1_record(
        child(**(child_changes or {})),
        ledger,
        records.execution_evidence(list(fills)),
    )


def classify(plans=(), found=(), touches=None, row=None, **changes):
    options = {
        "batch_exists": True,
        "symbol_planned": bool(plans),
        "sources_ok": True,
        "evaluated_at": DAY + timedelta(hours=3),
    }
    options.update(changes)
    return rules.classify(
        row or candidate(), list(plans), list(found), touches or {}, **options
    )

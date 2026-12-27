from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.models.execution_ledger import ExecutionLedger
from app.services.execution_ledger.recorded_fills import (
    OrderFillFacts,
    order_fill_facts,
)

pytestmark = pytest.mark.unit
FIRST = datetime(2026, 9, 3, tzinfo=UTC)
LAST = FIRST + timedelta(seconds=10)


def fill(**changes):
    values = {
        "broker": "upbit",
        "account_mode": "live",
        "instrument_type": "crypto",
        "symbol": "BTC",
        "side": "sell",
        "currency": "KRW",
        "broker_order_id": "abc",
        "source": "reconciler",
        "fill_seq": 1,
        "filled_qty": Decimal("1"),
        "filled_at": FIRST,
        "filled_at_basis": "broker_fill_time",
        "fee_amount": Decimal("0.1001"),
        "fee_currency": "krw",
        "fee_basis": "broker_reported",
    }
    return ExecutionLedger(**(values | changes))


def test_websocket_only():
    row = fill(source="websocket", fill_seq=0, fee_amount=None)
    assert order_fill_facts([row], "KRW", Decimal(1)) == (
        OrderFillFacts(Decimal(1), FIRST, None),
        None,
    )


def test_reconciler_supersedes_websocket_before_validation():
    ws = fill(source="websocket", filled_at_basis="observed_at", fee_amount=None)
    assert order_fill_facts([ws, fill()], "KRW", Decimal(1)) == (
        OrderFillFacts(Decimal(1), FIRST, Decimal("0.1001")),
        None,
    )


def test_missing_and_quantity_precede_time():
    assert order_fill_facts([], "KRW", Decimal(1)) == (None, "fill_facts_missing")
    assert order_fill_facts([fill(fill_seq=0)], "KRW", Decimal("1.00000001")) == (
        None,
        "fill_facts_quantity_mismatch",
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"filled_at_basis": "broker_order_time"},
        {"filled_at_basis": "observed_at"},
        {"fill_seq": 0},
        {"source": "manual_import", "fill_seq": 0},
    ],
)
def test_unproven_time(changes):
    assert order_fill_facts([fill(**changes)], "KRW", Decimal(1)) == (
        None,
        "fill_facts_time_unproven",
    )


def test_latest_time_and_exact_fee_with_legacy_basis():
    rows = [
        fill(filled_at=LAST, fill_seq=2, fee_amount=Decimal("0.2002")),
        fill(filled_at_basis=None, fee_basis=None),
    ]
    assert order_fill_facts(rows, "KRW", Decimal("2.000000001")) == (
        OrderFillFacts(Decimal(2), LAST, Decimal("0.3003")),
        None,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"fee_amount": None},
        {"fee_currency": "USD"},
        {"fee_basis": "not_provided"},
        {"fee_basis": None, "fee_amount": Decimal(0)},
    ],
)
def test_fee_is_never_partial(changes):
    facts, reason = order_fill_facts(
        [fill(), fill(fill_seq=2, **changes)], "KRW", Decimal(2)
    )
    assert reason is None and facts is not None and facts.fee is None

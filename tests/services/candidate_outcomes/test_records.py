"""Order records read from each journal and ledger (pure, hk 8468)."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from app.services.candidate_outcomes import records

AT = datetime(2026, 12, 3, 0, 10, tzinfo=UTC)


def ledger_fill(source, qty, price, *, broker="kis", mode="mock", basis=None, **kw):
    base = {
        "broker": broker,
        "account_mode": mode,
        "instrument_type": "equity_kr",
        "symbol": "123456",
        "side": "buy",
        "broker_order_id": "0000012345",
        "currency": "KRW",
        "filled_at": AT,
        "filled_at_basis": basis,
        "filled_qty": Decimal(qty),
        "filled_price": Decimal(price),
        "fee_basis": "not_provided",
        "fee_amount": Decimal(0),
        "fee_currency": "KRW",
        "tax_amount": None,
        "source": source,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_two_websocket_notices_of_one_kis_order_are_never_added():
    found = records.execution_evidence(
        [ledger_fill("websocket", 5, 100), ledger_fill("websocket", 5, 100)]
    )
    assert found.quantity == Decimal(5)
    assert found.fee is None


def test_the_reconciler_cumulative_row_wins_over_websocket_notices():
    found = records.execution_evidence(
        [ledger_fill("websocket", 4, 100), ledger_fill("reconciler", 10, 101)]
    )
    assert (found.quantity, found.price) == (Decimal(10), Decimal(101))


def test_an_order_number_is_matched_without_leading_zeros_and_per_kst_day():
    key = records.order_key(
        broker="kis",
        account_mode="mock",
        symbol="123456",
        side="buy",
        currency="KRW",
        order_no="12345",
        sent_at=AT,
    )
    assert key == records.row_key(ledger_fill("websocket", 1, 100))
    other_day = ledger_fill(
        "websocket", 1, 100, filled_at=datetime(2026, 12, 4, 0, 10, tzinfo=UTC)
    )
    assert key != records.row_key(other_day)

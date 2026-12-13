"""Only mutually consistent, complete exchange responses prove a fill."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D

import pytest

from app.services.brokers.binance.spot_live_pilot.evidence import (
    EvidenceError,
    ExpectedOrder,
    _decimal,
    _journal_decimal,
    validate_observation_progress,
    validate_order_and_trades,
)

EXPECTED = ExpectedOrder("p7-test", "BTCUSDT", "BUY", "GTC", D("100"), D("1"))
ORDER = {
    "symbol": "BTCUSDT",
    "orderId": 123,
    "clientOrderId": "p7-test",
    "price": "100.00000000",
    "origQty": "1.00000000",
    "executedQty": "0.50000000",
    "cummulativeQuoteQty": "49.95000000",
    "status": "PARTIALLY_FILLED",
    "timeInForce": "GTC",
    "type": "LIMIT",
    "side": "BUY",
    "time": 1798761599000,
    "updateTime": 1798761600000,
}
TRADES = [
    {
        "symbol": "BTCUSDT",
        "id": 1,
        "orderId": 123,
        "price": "99.90000000",
        "qty": "0.50000000",
        "quoteQty": "49.95000000",
        "commission": "0.00050000",
        "commissionAsset": "BTC",
        "time": 1798761600000,
        "isBuyer": True,
    }
]


def _validate(order=ORDER, trades=TRADES, *, complete=True, expected=EXPECTED):
    return validate_order_and_trades(expected, order, trades, trades_complete=complete)


def test_partial_fill_preserves_the_exchange_commission():
    result = _validate()
    assert result.executed_quantity == D("0.5")
    assert result.fills[0]["commission"] == "0.00050000"
    assert result.fills[0]["commission_asset"] == "BTC"
    assert result.terminal is False


def test_small_commission_preserves_wire_decimal_text():
    trade = {**TRADES[0], "commission": "0.00000010"}
    assert _validate(trades=[trade]).fills[0]["commission"] == "0.00000010"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("clientOrderId", "foreign"),
        ("symbol", "ETHUSDT"),
        ("side", "SELL"),
        ("type", "MARKET"),
        ("timeInForce", "IOC"),
        ("price", "99"),
        ("origQty", "2"),
    ],
)
def test_order_identity_must_match_claim(field, value):
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order={**ORDER, field: value})


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"orderId": 999}, "trade_identity_conflict"),
        ({"symbol": "ETHUSDT"}, "trade_identity_conflict"),
        ({"isBuyer": False}, "trade_identity_conflict"),
        ({"time": 1798761600001}, "trade_identity_conflict"),
        ({"price": "100.01"}, "trade_price_outside_limit"),
        ({"qty": "0.4"}, "trade_quote_inconsistent"),
        ({"quoteQty": "49"}, "trade_quote_inconsistent"),
        ({"commission": None}, "evidence_decimal_invalid"),
        ({"commissionAsset": None}, "commission_asset_unknown"),
    ],
)
def test_trade_mismatch_never_becomes_a_fill(changes, reason):
    trade = {**TRADES[0], **changes}
    with pytest.raises(EvidenceError, match=reason):
        _validate(trades=[trade])


def test_duplicate_or_truncated_trade_page_is_not_evidence():
    with pytest.raises(EvidenceError, match="trade_identity_conflict"):
        _validate(trades=TRADES + deepcopy(TRADES))
    with pytest.raises(EvidenceError, match="evidence_incomplete"):
        _validate(complete=False)


def test_cancel_id_requires_the_same_known_exchange_order():
    cancelled = {**ORDER, "clientOrderId": "p7c-test", "status": "CANCELED"}
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order=cancelled)
    expected = replace(EXPECTED, known_order_id=123, cancel_client_ids=("p7c-test",))
    assert _validate(order=cancelled, expected=expected).terminal is True
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order={**cancelled, "orderId": 124}, expected=expected)


def test_externally_cancelled_known_order_keeps_bound_identity_and_fill_evidence():
    cancelled = {**ORDER, "clientOrderId": "external-cancel-123", "status": "CANCELED"}
    known = replace(EXPECTED, known_order_id=123)
    assert _validate(order=cancelled, expected=known).fills[0]["trade_id"] == "1"
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order=cancelled)
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order={**cancelled, "status": "PARTIALLY_FILLED"}, expected=known)
    with pytest.raises(EvidenceError, match="order_identity_mismatch"):
        _validate(order={**cancelled, "price": "99"}, expected=known)
    with pytest.raises(EvidenceError, match="trade_totals_mismatch"):
        _validate(order=cancelled, trades=[], expected=known)


def test_zero_fill_requires_an_explicit_zero_order_and_empty_trades():
    empty = {**ORDER, "executedQty": "0", "cummulativeQuoteQty": "0", "status": "NEW"}
    result = _validate(order=empty, trades=[])
    assert result.executed_quantity == 0 and result.fills == ()
    with pytest.raises(EvidenceError, match="trade_totals_mismatch"):
        _validate(trades=[])


def test_trade_quote_must_match_own_price_times_quantity_even_if_totals_match():
    trade = {**TRADES[0], "quoteQty": "1"}
    order = {**ORDER, "cummulativeQuoteQty": "1"}
    with pytest.raises(EvidenceError, match="trade_quote_inconsistent"):
        _validate(order=order, trades=[trade])


def test_persisted_padded_zero_can_progress_but_wire_parser_stays_strict():
    previous = {
        "order_id": 123,
        "status": "NEW",
        "executed_quantity": "0E-8",
        "quote_quantity": "0E-8",
    }
    current = {
        **previous,
        "status": "CANCELED",
        "executed_quantity": "0.00000000",
        "quote_quantity": "0",
    }
    validate_observation_progress(previous, current)
    with pytest.raises(EvidenceError, match="evidence_decimal_invalid"):
        _decimal("0E-8")


@pytest.mark.parametrize("value", ["0E-999", "0E+999", "NaN", "-1", "1e99", True])
def test_journal_decimal_rejects_unbounded_or_invalid_values(value):
    with pytest.raises(EvidenceError, match="journal_decimal_invalid"):
        _journal_decimal(value)

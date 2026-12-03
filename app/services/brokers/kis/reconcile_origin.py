"""Fail-closed provenance for KIS live ledger reconciliation."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.order_proposals import OrderProposalRung
from app.models.review import KISLiveOrderLedger

_ASCII_WHITESPACE = " \t\n\r\f\v"


def _trim(column: Any) -> Any:
    return func.btrim(func.coalesce(column, ""), _ASCII_WHITESPACE)


def _order_key(column: Any) -> Any:
    return func.nullif(func.ltrim(_trim(column), "0"), "")


def normalized_kis_order_id(value: Any) -> str:
    return value.strip(_ASCII_WHITESPACE).lstrip("0") if isinstance(value, str) else ""


def normalized_kis_order_expression(column: Any) -> Any:
    return _order_key(column)


def correlation_identifiers_conflict(row: Any, candidate: Any) -> bool:
    """The content hash alone cannot join two different known orders."""

    def key(value: Any) -> str:
        return value.strip(_ASCII_WHITESPACE) if isinstance(value, str) else ""

    order_a = normalized_kis_order_id(row.order_no)
    order_b = normalized_kis_order_id(candidate.broker_order_id)
    key_a, key_b = key(row.idempotency_key), key(candidate.idempotency_key)
    if (order_a and order_b and order_a == order_b) or (
        key_a and key_b and key_a == key_b
    ):
        return False
    return bool(
        (order_a and order_b and order_a != order_b)
        or (key_a and key_b and key_a != key_b)
    )


def manual_review_expression() -> Any:
    """Match E1, incomplete provenance, and order IDs ambiguous with E1."""
    ledger = KISLiveOrderLedger
    child = ExecutionChildRequest
    intent = ExecutionIntent
    e1_keys = (
        select(child.idempotency_key)
        .join(intent, intent.id == child.intent_id)
        .where(intent.account == "kis_live", child.idempotency_key.is_not(None))
    )
    # Broker numbers are reused. This is only a supplementary ambiguity
    # check: the durable E1 reason and child key cover even a very late insert.
    # Bound number-only matches to the same instrument/side and a short window
    # after reservation so unrelated old orders do not stay held forever.
    e1_orders = (
        select(_order_key(child.broker_order_id))
        .join(intent, intent.id == child.intent_id)
        .where(
            intent.account == "kis_live",
            intent.symbol == ledger.symbol,
            intent.side == ledger.side,
            child.created_at <= ledger.created_at,
            ledger.created_at < child.created_at + timedelta(days=2),
            _order_key(child.broker_order_id).is_not(None),
        )
    )
    return or_(
        func.substr(func.lower(_trim(ledger.reason)), 1, 14) == "intent_gateway",
        func.substr(func.lower(_trim(ledger.correlation_id)), 1, 3) == "e1:",
        and_(_trim(ledger.reason) == "", _trim(ledger.idempotency_key) == ""),
        _order_key(ledger.order_no).is_(None),
        _trim(ledger.symbol) == "",
        func.coalesce(ledger.side, "").not_in(("buy", "sell")),
        func.coalesce(ledger.account_mode, "") != "kis_live",
        func.coalesce(ledger.broker, "") != "kis",
        func.coalesce(ledger.instrument_type, "") != "equity_kr",
        func.coalesce(ledger.idempotency_key.in_(e1_keys), False),
        func.coalesce(_order_key(ledger.order_no).in_(e1_orders), False),
    )


def obvious_manual_review(row: Any) -> bool:
    """Do not query the broker when the marker is explicit or malformed."""
    reason = getattr(row, "reason", None)
    correlation = getattr(row, "correlation_id", None)
    key = getattr(row, "idempotency_key", None)
    if reason is not None and not isinstance(reason, str):
        return True
    if correlation is not None and not isinstance(correlation, str):
        return True
    if key is not None and not isinstance(key, str):
        return True
    if not (isinstance(reason, str) and reason.strip(_ASCII_WHITESPACE)) and not (
        isinstance(key, str) and key.strip(_ASCII_WHITESPACE)
    ):
        return True
    if isinstance(reason, str) and reason.strip(_ASCII_WHITESPACE).lower().startswith(
        "intent_gateway"
    ):
        return True
    if isinstance(correlation, str) and correlation.strip(
        _ASCII_WHITESPACE
    ).lower().startswith("e1:"):
        return True
    order_no, symbol, side = (
        getattr(row, "order_no", None),
        getattr(row, "symbol", None),
        getattr(row, "side", None),
    )
    return (
        not isinstance(order_no, str)
        or not order_no.strip(_ASCII_WHITESPACE).lstrip("0")
        or not isinstance(symbol, str)
        or not symbol.strip(_ASCII_WHITESPACE)
        or side not in {"buy", "sell"}
        or getattr(row, "account_mode", None) != "kis_live"
        or getattr(row, "broker", None) != "kis"
        or getattr(row, "instrument_type", None) != "equity_kr"
    )


async def requires_manual_review(db: AsyncSession, row: Any) -> bool:
    if obvious_manual_review(row):
        return True
    value = (
        await db.execute(
            select(manual_review_expression()).where(KISLiveOrderLedger.id == row.id)
        )
    ).scalar_one_or_none()
    # A disappeared row, an unreadable marker, or an unexpected result is not
    # evidence that the order originated outside E1.
    return value is not False


async def rung_has_manual_kis_evidence(db: AsyncSession, rung_id: int) -> bool:
    """Do not discard a held KIS sibling when projecting another ledger row."""
    ledger = KISLiveOrderLedger
    rung = OrderProposalRung
    matches = or_(
        and_(
            _order_key(ledger.order_no).is_not(None),
            _order_key(ledger.order_no) == _order_key(rung.broker_order_id),
        ),
        and_(
            _order_key(ledger.order_no).is_(None),
            _trim(ledger.order_no) != "",
            _order_key(rung.broker_order_id).is_(None),
            _trim(rung.broker_order_id) != "",
        ),
        and_(
            ledger.idempotency_key.is_not(None),
            ledger.idempotency_key == rung.idempotency_key,
        ),
        and_(
            ledger.correlation_id.is_not(None),
            ledger.correlation_id == rung.correlation_id,
            # Correlation hashes describe the order's contents, so distinct
            # orders can share one. Strong identifiers that disagree rule out
            # a correlation-only sibling; missing identifiers remain ambiguous.
            or_(
                _order_key(ledger.order_no).is_(None),
                _order_key(rung.broker_order_id).is_(None),
                _order_key(ledger.order_no) == _order_key(rung.broker_order_id),
            ),
            or_(
                _trim(ledger.idempotency_key) == "",
                _trim(rung.idempotency_key) == "",
                ledger.idempotency_key == rung.idempotency_key,
            ),
        ),
    )
    statement = (
        select(ledger.id)
        .join(rung, matches)
        .where(rung.id == rung_id, manual_review_expression())
        .limit(1)
    )
    return (await db.execute(statement)).scalar_one_or_none() is not None

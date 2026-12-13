"""Validate a pilot order and its fills against Binance GET evidence."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any


class EvidenceError(ValueError):
    """Evidence is missing, malformed or inconsistent; preserve reservations."""


@dataclass(frozen=True, slots=True)
class ExpectedOrder:
    client_order_id: str
    symbol: str
    side: str
    time_in_force: str
    price: Decimal
    quantity: Decimal
    known_order_id: int | None = None
    cancel_client_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OrderEvidence:
    order_id: int
    status: str
    executed_quantity: Decimal
    quote_quantity: Decimal
    order_time_ms: int
    fills: tuple[dict[str, Any], ...]

    @property
    def terminal(self) -> bool:
        return self.status in {
            "FILLED",
            "CANCELED",
            "REJECTED",
            "EXPIRED",
            "EXPIRED_IN_MATCH",
        }


def effective_limit_price(
    claim: Mapping[str, Any], dispatch: Mapping[str, Any] | None
) -> Decimal:
    """Read a single pre-send fillwire repricing from the durable dispatch."""
    original = claim.get("limit_price")
    if type(original) is not Decimal or not original.is_finite() or original <= 0:
        raise EvidenceError("claim_price_invalid")
    if dispatch is None:
        return original
    details = dispatch.get("details")
    if not isinstance(details, Mapping):
        raise EvidenceError("dispatch_price_invalid")
    if "effective_limit_price" not in details:
        return original
    raw = details["effective_limit_price"]
    if (
        claim.get("origin") != "fillwire"
        or claim.get("side") != "SELL"
        or claim.get("time_in_force") != "IOC"
    ):
        raise EvidenceError("dispatch_price_invalid")
    current = _decimal(raw, positive=True)
    if current < original:
        raise EvidenceError("dispatch_price_invalid")
    return current


def validate_observation_progress(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> None:
    """A stale exchange read cannot reopen or reduce a proven order."""
    old_status, new_status = previous.get("status"), current.get("status")
    allowed = {
        "NEW": {
            "NEW",
            "PARTIALLY_FILLED",
            "PENDING_CANCEL",
            "FILLED",
            "CANCELED",
            "REJECTED",
            "EXPIRED",
            "EXPIRED_IN_MATCH",
        },
        "PARTIALLY_FILLED": {
            "PARTIALLY_FILLED",
            "PENDING_CANCEL",
            "FILLED",
            "CANCELED",
            "EXPIRED",
            "EXPIRED_IN_MATCH",
        },
        "PENDING_CANCEL": {
            "PENDING_CANCEL",
            "PARTIALLY_FILLED",
            "FILLED",
            "CANCELED",
            "EXPIRED",
            "EXPIRED_IN_MATCH",
        },
    }
    terminal = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
    if not isinstance(old_status, str) or not isinstance(new_status, str):
        raise EvidenceError("order_observation_regressed")
    old_qty = _journal_decimal(previous.get("executed_quantity"))
    new_qty = _journal_decimal(current.get("executed_quantity"))
    old_quote = _journal_decimal(previous.get("quote_quantity"))
    new_quote = _journal_decimal(current.get("quote_quantity"))
    if (
        type(previous.get("order_id")) is not int
        or type(current.get("order_id")) is not int
        or previous["order_id"] != current["order_id"]
        or (
            previous.get("order_time_ms") is not None
            and previous.get("order_time_ms") != current.get("order_time_ms")
        )
        or new_qty < old_qty
        or new_quote < old_quote
        or (
            old_status in terminal
            and (
                new_status != old_status or new_qty != old_qty or new_quote != old_quote
            )
        )
        or (
            old_status not in terminal
            and new_status not in allowed.get(old_status, set())
        )
    ):
        raise EvidenceError("order_observation_regressed")


def _decimal(value: object, *, positive: bool = False) -> Decimal:
    if (
        not isinstance(value, str)
        or len(value) > 80
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)
    ):
        raise EvidenceError("evidence_decimal_invalid")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise EvidenceError("evidence_decimal_invalid") from None
    if (
        not result.is_finite()
        or result.as_tuple().exponent < -18
        or (result and result.adjusted() > 19)
        or result < 0
        or (positive and result == 0)
    ):
        raise EvidenceError("evidence_decimal_invalid")
    return result


def _journal_decimal(value: object, *, positive: bool = False) -> Decimal:
    """Read bounded persisted decimals, including older exponent notation."""
    if (
        not isinstance(value, str)
        or len(value) > 80
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]{1,3})?", value)
    ):
        raise EvidenceError("journal_decimal_invalid")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise EvidenceError("journal_decimal_invalid") from None
    exponent = result.as_tuple().exponent
    if (
        not result.is_finite()
        or not isinstance(exponent, int)
        or not -18 <= exponent <= 19
        or (result and result.adjusted() > 19)
        or result < 0
        or (positive and result == 0)
    ):
        raise EvidenceError("journal_decimal_invalid")
    return result


def validate_prior_fills(
    previous: list[Mapping[str, Any]], current: tuple[dict[str, Any], ...]
) -> None:
    """A complete read cannot replace or change an already recorded fill."""
    numeric = {"quantity", "price", "quote_quantity", "commission"}
    fields = {
        "trade_id",
        "order_id",
        "side",
        "quantity",
        "price",
        "quote_quantity",
        "commission",
        "commission_asset",
        "time_ms",
    }
    new_by_id: dict[str, Mapping[str, Any]] = {}
    for fill in current:
        trade_id = fill.get("trade_id")
        if not isinstance(trade_id, str) or trade_id in new_by_id:
            raise EvidenceError("trade_history_conflict")
        new_by_id[trade_id] = fill
    seen: set[str] = set()
    for row in previous:
        trade_id = row.get("trade_id")
        old = row.get("details")
        if (
            not isinstance(trade_id, str)
            or trade_id in seen
            or not isinstance(old, Mapping)
            or old.get("trade_id") != trade_id
            or trade_id not in new_by_id
        ):
            raise EvidenceError("trade_history_conflict")
        seen.add(trade_id)
        new = new_by_id[trade_id]
        for field in fields:
            if field not in old or field not in new:
                raise EvidenceError("trade_history_conflict")
            if field in numeric:
                if _journal_decimal(old[field]) != _journal_decimal(new[field]):
                    raise EvidenceError("trade_history_conflict")
            elif type(old[field]) is not type(new[field]) or old[field] != new[field]:
                raise EvidenceError("trade_history_conflict")


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise EvidenceError("evidence_id_invalid")
    return value


def validate_order_and_trades(
    expected: ExpectedOrder,
    order: object,
    trades: object,
    *,
    trades_complete: bool,
) -> OrderEvidence:
    """Return fills only after a complete, matching pair of GET responses.

    The optional cancel IDs must come from this order's durable cancel claims.
    They are usable only when the previously bound exchange order ID matches.
    """
    if (
        trades_complete is not True
        or not isinstance(order, Mapping)
        or not isinstance(trades, list)
    ):
        raise EvidenceError("evidence_incomplete")
    order_id = _integer(order.get("orderId"))
    client_id = order.get("clientOrderId")
    matches_original = client_id == expected.client_order_id
    matches_owned_cancel = (
        expected.known_order_id is not None
        and order_id == expected.known_order_id
        and client_id in expected.cancel_client_ids
    )
    # Binance may replace clientOrderId when an already-bound order is
    # cancelled elsewhere. The immutable exchange order ID and terms plus a
    # complete trade read still prove this terminal order belongs to the claim.
    matches_external_cancel = (
        expected.known_order_id is not None
        and order_id == expected.known_order_id
        and order.get("status") == "CANCELED"
        and isinstance(client_id, str)
        and re.fullmatch(r"[A-Za-z0-9._:/-]{1,36}", client_id) is not None
    )
    if (
        not (matches_original or matches_owned_cancel or matches_external_cancel)
        or (expected.known_order_id is not None and order_id != expected.known_order_id)
        or order.get("symbol") != expected.symbol
        or order.get("side") != expected.side
        or order.get("type") != "LIMIT"
        or order.get("timeInForce") != expected.time_in_force
        or _decimal(order.get("price"), positive=True) != expected.price
        or _decimal(order.get("origQty"), positive=True) != expected.quantity
    ):
        raise EvidenceError("order_identity_mismatch")
    status = order.get("status")
    if not isinstance(status, str) or status not in {
        "NEW",
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCELED",
        "PENDING_CANCEL",
        "REJECTED",
        "EXPIRED",
        "EXPIRED_IN_MATCH",
    }:
        raise EvidenceError("order_status_unknown")
    executed = _decimal(order.get("executedQty"))
    quote = _decimal(order.get("cummulativeQuoteQty"))
    order_time = _integer(order.get("time"))
    updated_time = _integer(order.get("updateTime"))
    if order_time == 0 or updated_time < order_time:
        raise EvidenceError("order_time_invalid")
    if (
        executed > expected.quantity
        or (status == "NEW" and executed != 0)
        or (status == "REJECTED" and executed != 0)
        or (status == "PARTIALLY_FILLED" and executed == 0)
        or (status == "FILLED" and executed != expected.quantity)
    ):
        raise EvidenceError("order_quantity_conflict")

    seen: set[int] = set()
    fills: list[dict[str, Any]] = []
    with localcontext() as context:
        context.prec = 100
        quantity_sum = Decimal(0)
        quote_sum = Decimal(0)
        for row in trades:
            if not isinstance(row, Mapping):
                raise EvidenceError("trade_invalid")
            trade_id = _integer(row.get("id"))
            when = _integer(row.get("time"))
            if (
                trade_id in seen
                or not order_time <= when <= updated_time
                or row.get("symbol") != expected.symbol
                or _integer(row.get("orderId")) != order_id
                or type(row.get("isBuyer")) is not bool
                or row["isBuyer"] != (expected.side == "BUY")
            ):
                raise EvidenceError("trade_identity_conflict")
            seen.add(trade_id)
            qty = _decimal(row.get("qty"), positive=True)
            price = _decimal(row.get("price"), positive=True)
            if (expected.side == "BUY" and price > expected.price) or (
                expected.side == "SELL" and price < expected.price
            ):
                raise EvidenceError("trade_price_outside_limit")
            quote_qty = _decimal(row.get("quoteQty"), positive=True)
            # The exchange's rounding mode for this historical fill is not
            # established. Accept only the provably exact product for now.
            if quote_qty != price * qty:
                raise EvidenceError("trade_quote_inconsistent")
            _decimal(row.get("commission"))
            asset = row.get("commissionAsset")
            if not isinstance(asset, str) or not re.fullmatch(r"[A-Z0-9]{1,20}", asset):
                raise EvidenceError("commission_asset_unknown")
            quantity_sum += qty
            quote_sum += quote_qty
            fills.append(
                {
                    "trade_id": str(trade_id),
                    "order_id": order_id,
                    "side": expected.side,
                    "quantity": str(qty),
                    "price": str(price),
                    "quote_quantity": str(quote_qty),
                    "commission": row["commission"],
                    "commission_asset": asset,
                    "time_ms": when,
                }
            )
        if quantity_sum != executed or quote_sum != quote:
            raise EvidenceError("trade_totals_mismatch")
    return OrderEvidence(order_id, status, executed, quote, order_time, tuple(fills))

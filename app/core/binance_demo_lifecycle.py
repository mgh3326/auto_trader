"""Durable Spot Demo operation identities and receipts for the E1 client."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.core.binance_demo_ids import e1_client_order_id

_ROOT = re.compile(r"bdm-[0-9a-f]{24}")
BINANCE_DEMO_BUYS_ENABLED_ENV = "EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED"


def binance_demo_buys_enabled() -> bool:
    """Select the sole Binance Spot Demo level-plan entry path."""
    return os.environ.get(BINANCE_DEMO_BUYS_ENABLED_ENV) == "true"


def bound_root(authorization: str) -> str | None:
    """Legacy authorizations have no root binding and cannot start a new exit."""
    _, marker, root = authorization.partition(":root:")
    return root if marker and _ROOT.fullmatch(root) else None


def floor_exit_price(
    value: Decimal, *, min_price: Decimal, tick_size: Decimal
) -> Decimal | None:
    """Highest positive PRICE_FILTER tick at or below an authorized price."""
    if (
        not all(part.is_finite() for part in (value, min_price, tick_size))
        or value <= 0
        or min_price < 0
        or tick_size < 0
        or value < min_price
    ):
        return None
    if tick_size == 0:
        return value
    steps = ((value - min_price) / tick_size).to_integral_value(rounding=ROUND_FLOOR)
    price = min_price + steps * tick_size
    return price if price > 0 else None


@dataclass(frozen=True, slots=True)
class E1Operation:
    intent_id: UUID
    child_id: int
    child_key: str
    fingerprint: str
    root_id: str | None

    @property
    def client_order_id(self) -> str:
        return e1_client_order_id(self.child_key)


@dataclass(frozen=True, slots=True)
class OwnedPosition:
    root_id: str
    acquired: Decimal
    settled: Decimal
    working: Decimal
    unresolved: bool
    exit_price_ceiling: Decimal | None = None
    exit_plan_id: int | None = None

    @property
    def residual(self) -> Decimal:
        return max(self.acquired - self.settled, Decimal(0))

    @property
    def available(self) -> Decimal:
        return max(self.acquired - self.settled - self.working, Decimal(0))


class OperationState(StrEnum):
    NOT_SENT = "not_sent"
    ACCEPTED = "accepted"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class OperationReceipt:
    state: OperationState
    detail: dict[str, Any]
    broker_order_id: str | None = None
    reason: str | None = None


def is_e1(metadata: dict[str, Any]) -> bool:
    return metadata.get("operation_owner") == "e1" or metadata.get("e1_claim") is True


FILLED_STATES = ("filled", "closed", "reconciled")
UNSENT_SEND_STATES = frozenset({"absent_at_broker", "rejected", "rejected_pre_send"})


@dataclass(frozen=True, slots=True)
class LedgerEvidence:
    state: str
    broker_order_id: str | None
    send_state: str | None
    fingerprint: str | None
    legacy_cancel_id: str | None = None


def classify(evidence: LedgerEvidence) -> tuple[str, str | None]:
    """What a ledger row proves: ``(accepted|existed|not_sent|open|unproven, id)``.

    ``existed``: the broker held and ended the order without a fill, but its id was
    never recorded; the order was sent, so it is never released as unsent.
    """
    if evidence.state == "ownership_unproven":
        return "unproven", None
    if evidence.state in FILLED_STATES:
        return (
            ("accepted", evidence.broker_order_id)
            if evidence.broker_order_id
            else (
                "unproven",
                None,
            )
        )
    if evidence.state == "cancelled":
        if evidence.send_state in UNSENT_SEND_STATES:
            return "not_sent", None
        # Terminal at the broker with no fill (an IOC that expired): the order existed.
        if evidence.broker_order_id:
            return "accepted", evidence.broker_order_id
        if evidence.send_state == "cancelled":
            return "existed", None
        return "unproven", None
    return "open", None

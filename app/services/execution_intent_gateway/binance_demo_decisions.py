"""hk 8793 — refusal rules for a ``binance_spot_demo`` intent and its children. Pure.

No DB, no network, no clock. The store loads :class:`BinanceFacts` while it holds the
key lock and the intent row lock, so the facts are complete when a rule reads them.

The account is mock-only (a demo exchange, play money), so it has no kill row, mandate
or sleeve. What bounds it is the intent: its caps, its plan version, its expiry, and
the one-order-per-symbol-at-a-time settlement rule the other level plan accounts use.

Prices are whole units of 1e-8 USDT in ``limit_price_krw`` for this account (see
``schemas.execution_intent.BINANCE_USDT_SCALE``); quantities are exact decimals.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final

from app.core.binance_demo_lifecycle import bound_root
from app.schemas.execution_intent import (
    BINANCE_DEMO_ACCOUNT,
    BINANCE_USDT_SCALE,
    MAX_BINANCE_DEMO_NOTIONAL_E8,
    AnyChild,
    BinanceDemoSubmitChild,
)
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    Refusal,
)

#: Why a reserved child is proven never to have reached the broker. The journal
#: trigger accepts ``sending -> not_sent`` only with one of these (a literal copy is
#: in ``20261212_hk8793_binance_demo_intent``; a test keeps the two equal).
NOT_SENT_REASONS: Final[frozenset[str]] = frozenset(
    {
        "plan_version_stale",
        "prior_intent_unsettled",
        "quantity_cap_exceeded",
        "authorization_expired",
        "account_mismatch",
        "lower_guard_refused",
        "price_normalization_mismatch",
        Refusal.PRICE_OUTSIDE_BOUND.value,
        "strategy_not_live",
        "strategy_unavailable",
        "balance_not_sufficient",
        "demo_unavailable",
        Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value,
        Refusal.BINANCE_DEMO_EXIT_UNVERIFIED.value,
        Refusal.BINANCE_DEMO_ROOT_UNBOUND.value,
        Refusal.DELIVERY_NOT_APPLICABLE.value,
    }
)


def not_sent_reason(reason: str | None) -> str:
    """A reason the journal accepts for a proven non-send (else ``lower_guard_refused``)."""
    if reason == Refusal.BINANCE_DEMO_BUYS_DISABLED:
        return "demo_unavailable"
    return reason if reason in NOT_SENT_REASONS else "lower_guard_refused"


def release_refusal(intent: IntentSnapshot, *, buys_enabled: bool) -> Refusal | None:
    """An exit must still be triggered and bound to its proven root."""
    if intent.side == "buy":
        return None if buys_enabled else Refusal.BINANCE_DEMO_BUYS_DISABLED
    if intent.level_plan_delivery != "trigger" or intent.level_plan_leg not in {
        "target",
        "stop",
    }:
        return Refusal.DELIVERY_NOT_APPLICABLE
    if bound_root(intent.authorization_ref) is None:
        return Refusal.BINANCE_DEMO_ROOT_UNBOUND
    return None


@dataclass(frozen=True, slots=True)
class BinanceFacts:
    """What the store read under the locks."""

    #: The newest ``public.level_plans`` version of the symbol (``None``: none stored).
    latest_plan_version: int | None
    #: Another ``binance_spot_demo`` intent of the symbol still has an order the
    #: ledger has not settled (a ``sending``/``uncertain`` child, or an accepted one
    #: whose hk 8701 ledger row is not terminal).
    prior_unsettled: bool
    #: The retiring Python level-plan executor already traded this plan version
    #: (two runners must never trade the same plan).
    executor_owns_plan: bool
    buys_enabled: bool = False
    #: The strategy's registry stage for market ``binance`` still authorizes sends.
    strategy_authorized: bool = True
    #: The intent's plan row belongs to the current live ``binance`` batch.
    in_current_batch: bool = True
    #: A sell only: what this account's own proven fills still cover, after the
    #: settled sells and every pending sell of the symbol. ``None``: not read / buy.
    remaining_proven: Decimal | None = None
    exit_price_ceiling: Decimal | None = None
    symbol_has_manual_root: bool = False


@dataclass(frozen=True, slots=True)
class BinanceDecision:
    """``refusal is None`` allows the forward. ``journal`` says whether a row is kept."""

    refusal: Refusal | None = None
    #: A string reason outside the :class:`Refusal` enum (kept as text).
    refusal_text: str | None = None
    journal: bool = True

    @property
    def reason(self) -> str | None:
        if self.refusal is not None:
            return self.refusal.value
        return self.refusal_text


def _no_row(refusal: Refusal) -> BinanceDecision:
    return BinanceDecision(refusal=refusal, journal=False)


def notional_e8(quantity: Decimal, price_e8: int) -> int:
    """The notional of one order in whole 1e-8 USDT, rounded up (never understated)."""
    return int(math.ceil(quantity * price_e8))


def sent_exposure(children: Sequence[ChildSnapshot]) -> tuple[Decimal, int]:
    """Quantity and notional the intent's children may have reached.

    Rows proven not sent do not count. Every other row counts, a cancelled or
    uncertain one included: without fill evidence the gateway cannot prove the
    quantity is free again, so an intent's caps bound everything it ever sent.
    """
    quantity = Decimal(0)
    notional = 0
    for child in children:
        if (
            child.state in NEVER_SENT_STATES
            or child.quantity_decimal is None
            or child.limit_price_krw is None
        ):
            continue
        quantity += child.quantity_decimal
        notional += notional_e8(child.quantity_decimal, child.limit_price_krw)
    return quantity, notional


def shape_refusal(request: AnyChild) -> Refusal | None:
    """Only a decimal submit is a child of this account; there is no amend or cancel."""
    if not isinstance(request, BinanceDemoSubmitChild):
        return Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT
    return None


def _price_bound_refusal(
    intent: IntentSnapshot, price_e8: int, *, exit_price_ceiling: Decimal | None
) -> Refusal | None:
    """A buy may pay up to the limit and a reduce may sell down to its floor."""
    if intent.side == "buy":
        return (
            None if price_e8 <= intent.limit_price_krw else Refusal.PRICE_OUTSIDE_BOUND
        )
    if intent.side == "sell" and (
        price_e8 >= intent.limit_price_krw
        and (
            exit_price_ceiling is None
            or price_e8 <= exit_price_ceiling * BINANCE_USDT_SCALE
        )
    ):
        return None
    return Refusal.PRICE_OUTSIDE_BOUND


def decide_binance_child(
    request: AnyChild,
    *,
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    facts: BinanceFacts,
    now: datetime,
) -> BinanceDecision:
    """The refusal of one child at reservation, or an allowing decision."""
    shape = shape_refusal(request)
    if shape is not None:
        return _no_row(shape)
    assert isinstance(request, BinanceDemoSubmitChild)
    if intent.account != BINANCE_DEMO_ACCOUNT or intent.schema_version != 3:
        return _no_row(Refusal.ACCOUNT_MISMATCH)
    if refused := release_refusal(intent, buys_enabled=facts.buys_enabled):
        return (
            _no_row(refused)
            if refused is Refusal.BINANCE_DEMO_BUYS_DISABLED
            else BinanceDecision(refusal=refused)
        )
    if facts.symbol_has_manual_root:
        return BinanceDecision(refusal=Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT)
    if now >= intent.expires_at:
        return BinanceDecision(refusal=Refusal.AUTHORIZATION_EXPIRED)
    if (
        facts.latest_plan_version is None
        or intent.plan_version is None
        or facts.latest_plan_version != intent.plan_version
    ):
        return BinanceDecision(refusal=Refusal.PLAN_VERSION_STALE)
    if not facts.in_current_batch:
        return BinanceDecision(refusal=Refusal.PLAN_VERSION_STALE)
    if facts.executor_owns_plan or not facts.strategy_authorized:
        # The Python executor traded this plan version, or the strategy's stage no
        # longer authorizes sends: refuse. Not a new reason in the journal's list.
        return BinanceDecision(refusal=Refusal.STRATEGY_NOT_LIVE)
    if facts.prior_unsettled:
        return BinanceDecision(refusal=Refusal.PRIOR_INTENT_UNSETTLED)
    price_e8 = request.limit_price_e8
    price = _price_bound_refusal(
        intent, price_e8, exit_price_ceiling=facts.exit_price_ceiling
    )
    if price is not None:
        return BinanceDecision(refusal=price)
    quantity = Decimal(request.quantity_decimal)
    if intent.max_quantity_decimal is None:
        return _no_row(Refusal.ACCOUNT_MISMATCH)
    if intent.side == "sell" and (
        facts.remaining_proven is None or quantity > facts.remaining_proven
    ):
        # Every leg of every intent of this account and symbol draws on one pool of
        # proven fills, net of settled and pending sells.
        return BinanceDecision(refusal=Refusal.QUANTITY_CAP_EXCEEDED)
    sent_quantity, sent_notional = sent_exposure(children)
    if sent_quantity + quantity > intent.max_quantity_decimal:
        return BinanceDecision(refusal=Refusal.QUANTITY_CAP_EXCEEDED)
    order_notional = notional_e8(quantity, price_e8)
    if order_notional > MAX_BINANCE_DEMO_NOTIONAL_E8:
        return BinanceDecision(refusal=Refusal.LOCKED_ENVELOPE_CAP_EXCEEDED)
    if sent_notional + order_notional > intent.max_notional_krw:
        return BinanceDecision(refusal=Refusal.NOTIONAL_CAP_EXCEEDED)
    return BinanceDecision()


def check_before_send(
    intent: IntentSnapshot,
    *,
    facts: BinanceFacts,
    now: datetime,
    quantity: Decimal | None = None,
    limit_price_e8: int | None = None,
) -> str | None:
    """The proven-unsent reason read again just before the POST, or ``None``.

    ``facts`` must exclude the child being sent (its own quantity is ``quantity``).
    """
    if refused := release_refusal(intent, buys_enabled=facts.buys_enabled):
        return refused.value
    if now >= intent.expires_at:
        return "authorization_expired"
    if facts.symbol_has_manual_root:
        return Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value
    if (
        facts.latest_plan_version is None
        or facts.latest_plan_version != intent.plan_version
        or not facts.in_current_batch
    ):
        return "plan_version_stale"
    if facts.executor_owns_plan or not facts.strategy_authorized:
        return "strategy_not_live"
    if facts.prior_unsettled:
        return "prior_intent_unsettled"
    if limit_price_e8 is not None:
        refusal = _price_bound_refusal(
            intent, limit_price_e8, exit_price_ceiling=facts.exit_price_ceiling
        )
        if refusal is not None:
            return refusal.value
    if intent.side == "sell" and quantity is not None:
        if facts.remaining_proven is None or quantity > facts.remaining_proven:
            return "quantity_cap_exceeded"
    return None

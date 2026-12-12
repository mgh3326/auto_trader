"""ROB-1440 — the gateway's refusal rules as pure functions.

No DB, no network, no clock. The store calls :func:`decide` while it holds the
intent row lock, so ``children`` is complete for that intent.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.kis_mock_runner.control import KillMode
from app.services.kis_mock_runner.envelope import LOCKED_ENVELOPE

MOCK_ACCOUNTS: Final[frozenset[str]] = frozenset({"kis_mock", "alpaca_paper"})

Child = SubmitChild | AmendChild | CancelChild


class ChildState(StrEnum):
    SENDING = "sending"
    ACCEPTED = "accepted"
    UNCERTAIN = "uncertain"
    REFUSED = "refused"
    #: hk 5441, upbit_live only. ``shadowed``: a shadow intent's child passed
    #: every check and nothing was sent. ``not_sent``: a reserved child that is
    #: proven never to have reached the broker (design B29).
    SHADOWED = "shadowed"
    NOT_SENT = "not_sent"


#: States that never were an order: the gateway decided against it or proved it
#: was not sent. They hold no exposure and no lineage.
NEVER_SENT_STATES: Final = frozenset({ChildState.REFUSED, ChildState.NOT_SENT})


class Refusal(StrEnum):
    GATEWAY_DISABLED = "gateway_disabled"
    CONFIRM_REQUIRED = "confirm_required"
    INTENT_NOT_FOUND = "intent_not_found"
    ACCOUNT_NOT_MOCK = "account_not_mock"
    FORWARDER_UNAVAILABLE = "forwarder_unavailable"
    AUTHORIZATION_EXPIRED = "authorization_expired"
    SUBMISSIONS_KILLED = "submissions_killed"
    PRICE_OUTSIDE_BOUND = "price_outside_bound"
    QUANTITY_CAP_EXCEEDED = "quantity_cap_exceeded"
    BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT = "binance_demo_symbol_has_manual_root"
    BINANCE_DEMO_EXIT_UNVERIFIED = "binance_demo_exit_unverified"
    BINANCE_DEMO_BUYS_DISABLED = "binance_demo_buys_disabled"
    BINANCE_DEMO_ROOT_UNBOUND = "binance_demo_root_unbound"
    DELIVERY_NOT_APPLICABLE = "delivery_not_applicable"
    NOTIONAL_CAP_EXCEEDED = "notional_cap_exceeded"
    LOCKED_ENVELOPE_CAP_EXCEEDED = "locked_envelope_cap_exceeded"
    INVENTORY_CONSTRAINT_EXCEEDED = "inventory_constraint_exceeded"
    TARGET_NOT_FOUND = "target_not_found"
    TARGET_NOT_WORKING = "target_not_working"
    TARGET_SUPERSEDED = "target_superseded"
    # hk 5441 — upbit_live (docs/design/5438-go-execution-path.md §2).
    UPBIT_LIVE_DISABLED = "upbit_live_disabled"
    CHILD_SHAPE_INVALID_FOR_ACCOUNT = "child_shape_invalid_for_account"
    AMEND_UNSUPPORTED_FOR_ACCOUNT = "amend_unsupported_for_account"
    PRICE_OFF_TICK = "price_off_tick"
    PRICE_TICK_UNSUPPORTED = "price_tick_unsupported"
    MIN_NOTIONAL_NOT_MET = "min_notional_not_met"
    MANDATE_MISSING = "mandate_missing"
    MANDATE_EXPIRED = "mandate_expired"
    MANDATE_REVOKED = "mandate_revoked"
    MANDATE_SCOPE_MISMATCH = "mandate_scope_mismatch"
    MAX_OPEN_INTENTS_EXCEEDED = "max_open_intents_exceeded"
    SLEEVE_NOT_LIVE = "sleeve_not_live"
    SLEEVE_NOT_SHADOW = "sleeve_not_shadow"
    SLEEVE_LOSS_LIMIT_REACHED = "sleeve_loss_limit_reached"
    SLEEVE_BUDGET_EXCEEDED = "sleeve_budget_exceeded"
    SLEEVE_PNL_UNMEASURED = "sleeve_pnl_unmeasured"
    SLEEVE_USED_UNMEASURED = "sleeve_used_unmeasured"
    SLEEVE_UNREADABLE = "sleeve_unreadable"
    SLEEVE_HOLDINGS_UNMEASURED = "sleeve_holdings_unmeasured"
    EXIT_HANDOFF_ACTIVE = "exit_handoff_active"
    OPEN_SELL_INTENT_EXISTS = "open_sell_intent_exists"
    UNRESOLVED_PRIOR_ORDER = "unresolved_prior_order"
    LOSS_SELL_REQUIRES_CARD = "loss_sell_requires_card"
    AVG_PRICE_UNPROVEN = "avg_price_unproven"
    COOLDOWN_ACTIVE = "cooldown_active"
    OPERATOR_EXIT_INVALID = "operator_exit_invalid"
    ACCOUNT_MISMATCH = "account_mismatch"
    PRICE_NORMALIZATION_MISMATCH = "price_normalization_mismatch"
    LOWER_GUARD_REFUSED = "lower_guard_refused"
    BROKER_REJECTED = "broker_rejected"
    # hk 6991 — v3 intents bound to a daily_plan row (design 6939 §5).
    PLAN_VERSION_STALE = "plan_version_stale"
    PRIOR_INTENT_UNSETTLED = "prior_intent_unsettled"
    PLAN_GUARD_UNAVAILABLE = "plan_guard_unavailable"
    # hk 8219 — approved-strategy KIS live path.
    KIS_LIVE_DISABLED = "kis_live_disabled"
    STRATEGY_NOT_LIVE = "strategy_not_live"
    STRATEGY_UNAVAILABLE = "strategy_unavailable"
    STAGE_ONE_CAP_EXCEEDED = "stage_one_cap_exceeded"
    VENUE_UNAVAILABLE = "venue_unavailable"
    SESSION_CLOSED = "session_closed"
    # hk 8354 — the Toss live US path, switched off in the account row itself the
    # way :class:`Refusal` owns ``kis_live_disabled`` (``store_intent`` says it).
    TOSS_LIVE_US_DISABLED = "toss_live_us_disabled"
    # hk 8288 — KIS live NXT submit through the P2 shared journal. The pilot codes
    # are PilotJournalBlocked.code values; each proves the claim (and so the send)
    # never happened.
    KIS_LIVE_NXT_DISABLED = "kis_live_nxt_disabled"
    PILOT_KILLED = "pilot_killed"
    PILOT_ORDER_PENDING = "pilot_order_pending"
    PILOT_DAILY_ORDER_LIMIT = "pilot_daily_order_limit"
    PILOT_DAILY_LOSS_LIMIT = "pilot_daily_loss_limit"
    PILOT_GLOBAL_KILL = "pilot_global_kill"
    PILOT_ACCOUNT_BINDING = "pilot_account_binding"
    PILOT_POSITION_OPEN = "pilot_position_open"
    PILOT_ENVELOPE_REFUSED = "pilot_envelope_refused"
    PILOT_ORDER_TERMS_REFUSED = "pilot_order_terms_refused"
    PILOT_SELL_ENTRY_MISMATCH = "pilot_sell_entry_mismatch"


@dataclass(frozen=True, slots=True)
class IntentSnapshot:
    """A stored intent as read. Deliberately not re-validated by the schema, so
    the refusals below still hold for a row a later schema version wrote.
    """

    intent_id: UUID
    strategy: str
    account: str
    venue: str
    symbol: str
    side: str
    max_quantity: int
    max_notional_krw: int
    limit_price_krw: int
    max_slippage_bps: int
    position_at_authorization: int
    min_position_after: int
    max_position_after: int
    expires_at: datetime
    # hk 5441 — set only on a schema_version 2 (upbit_live) row. The integer
    # quantity fields above are 0 on such a row and are never read for it.
    schema_version: int = 1
    execution_mode: str | None = None
    mandate_id: UUID | None = None
    sleeve_id: int | None = None
    strategy_code_sha: str | None = None
    decision_ref: str | None = None
    origin: str | None = None
    operator_exit_id: UUID | None = None
    max_quantity_decimal: Decimal | None = None
    cap_remaining_quantity_decimal: Decimal | None = None
    position_at_authorization_decimal: Decimal | None = None
    min_position_after_decimal: Decimal | None = None
    max_position_after_decimal: Decimal | None = None
    created_at: datetime | None = None
    # hk 6991 — set only on a schema_version 3 row (a v1-shaped kis_mock intent
    # bound to one published daily_plan row, design 6939 §1.3).
    plan_head_id: UUID | None = None
    plan_version: int | None = None
    plan_row_key: str | None = None
    plan_account_ref: str | None = None
    plan_venue: str | None = None
    plan_session: str | None = None
    plan_action: str | None = None
    invalidation_price_krw: int | None = None
    # hk 8004 — set only on a schema_version 3 row bound to a level plan version
    # instead of a daily_plan row (``plan_head_id`` is then ``None``).
    level_plan_id: int | None = None
    level_plan_batch_id: int | None = None
    scoring_run_id: UUID | None = None
    level_plan_side: str | None = None
    # hk 8063 — set only on a level plan *reduce* intent: which price leg it is
    # (``target`` or ``stop``) and how its plan version is delivered.
    level_plan_leg: str | None = None
    level_plan_delivery: str | None = None
    authorization_ref: str = ""


def upbit_cap_detail(intent: IntentSnapshot) -> dict[str, str] | None:
    """The immutable portion of an Upbit reduce deferred by the per-order cap."""
    remaining = intent.cap_remaining_quantity_decimal
    if remaining is None:
        return None
    return {
        "reason": "cap_limited",
        "remaining_quantity_decimal": format(remaining, "f"),
    }


@dataclass(frozen=True, slots=True)
class ChildSnapshot:
    child_id: int
    idempotency_key: str
    request_digest: str
    action: str
    target_idempotency_key: str | None
    quantity: int | None
    limit_price_krw: int | None
    state: ChildState
    refusal_reason: str | None
    broker_order_id: str | None
    result: dict[str, Any] | None
    #: Committed before the send, so its KST day is the day the child was sent.
    created_at: datetime
    #: hk 5441 — the Upbit quantity; ``quantity`` is ``None`` on such a row.
    quantity_decimal: Decimal | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    """``refusal is None`` allows the forward."""

    refusal: Refusal | None = None
    target_broker_order_id: str | None = None


def _price_within_bound(intent: IntentSnapshot, price: int) -> bool:
    """A buy may pay up to the bound and a sell may give up to it, never further."""
    scaled = price * 10_000
    if intent.side == "buy":
        return scaled <= intent.limit_price_krw * (10_000 + intent.max_slippage_bps)
    if intent.side == "sell":
        return scaled >= intent.limit_price_krw * (10_000 - intent.max_slippage_bps)
    return False


def _root_of(key: str, by_key: dict[str, ChildSnapshot]) -> str:
    seen: set[str] = set()
    current = key
    while current not in seen:
        seen.add(current)
        row = by_key.get(current)
        if row is None or row.target_idempotency_key is None:
            return current
        current = row.target_idempotency_key
    return current


def _exposure_by_order(
    children: Sequence[ChildSnapshot],
) -> dict[str, tuple[int, int]]:
    """Quantity and notional each order may have reached, keyed by its submit.

    Each order counts at its high-water mark, because an amend with an unknown
    outcome may or may not have applied. Rows proven not sent do not count;
    cancelled and uncertain ones do: without fill evidence the gateway cannot
    prove the quantity is free again, so an intent's caps bound everything it ever
    sent.
    """
    by_key = {child.idempotency_key: child for child in children}
    exposure: dict[str, tuple[int, int]] = {}
    for child in children:
        if (
            child.state in NEVER_SENT_STATES
            or child.quantity is None
            or child.limit_price_krw is None
        ):
            continue
        root = _root_of(child.idempotency_key, by_key)
        quantity, notional = exposure.get(root, (0, 0))
        exposure[root] = (
            max(quantity, child.quantity),
            max(notional, child.quantity * child.limit_price_krw),
        )
    return exposure


def _caps_refusal(
    intent: IntentSnapshot,
    *,
    children: Sequence[ChildSnapshot],
    root: str,
    quantity: int,
    price: int,
) -> Refusal | None:
    notional = quantity * price
    if notional > LOCKED_ENVELOPE.max_single_notional_krw:
        return Refusal.LOCKED_ENVELOPE_CAP_EXCEEDED

    exposure = _exposure_by_order(children)
    held_quantity, held_notional = exposure.get(root, (0, 0))
    exposure[root] = (max(held_quantity, quantity), max(held_notional, notional))
    total_quantity = sum(value[0] for value in exposure.values())
    total_notional = sum(value[1] for value in exposure.values())

    if total_quantity > intent.max_quantity:
        return Refusal.QUANTITY_CAP_EXCEEDED
    if total_notional > intent.max_notional_krw:
        return Refusal.NOTIONAL_CAP_EXCEEDED

    start = intent.position_at_authorization
    projected = (
        start + total_quantity if intent.side == "buy" else start - total_quantity
    )
    if not intent.min_position_after <= projected <= intent.max_position_after:
        return Refusal.INVENTORY_CONSTRAINT_EXCEEDED
    return None


def _order_may_have_moved(
    target: ChildSnapshot, by_key: dict[str, ChildSnapshot]
) -> bool:
    """Whether a later child may have replaced or cancelled the target's order.

    Any later child that was not refused counts, including ``sending`` and
    ``uncertain`` ones: its outcome is unknown, so the target's broker order id can
    no longer be trusted until reconciliation.
    """
    return any(
        row.target_idempotency_key == target.idempotency_key
        and row.state not in NEVER_SENT_STATES
        for row in by_key.values()
    )


def _decide_cancel(request: CancelChild, by_key: dict[str, ChildSnapshot]) -> Decision:
    target = by_key.get(request.target_idempotency_key)
    if target is None or target.action == "cancel":
        return Decision(refusal=Refusal.TARGET_NOT_FOUND)
    if target.broker_order_id is None:
        return Decision(refusal=Refusal.TARGET_NOT_WORKING)
    if _order_may_have_moved(target, by_key):
        return Decision(refusal=Refusal.TARGET_SUPERSEDED)
    return Decision(target_broker_order_id=target.broker_order_id)


def _decide_amend(
    request: AmendChild,
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    by_key: dict[str, ChildSnapshot],
) -> Decision:
    target = by_key.get(request.target_idempotency_key)
    if target is None or target.action == "cancel":
        return Decision(refusal=Refusal.TARGET_NOT_FOUND)
    if target.state is not ChildState.ACCEPTED or target.broker_order_id is None:
        return Decision(refusal=Refusal.TARGET_NOT_WORKING)
    if _order_may_have_moved(target, by_key):
        return Decision(refusal=Refusal.TARGET_SUPERSEDED)
    refusal = _caps_refusal(
        intent,
        children=children,
        root=_root_of(target.idempotency_key, by_key),
        quantity=request.quantity,
        price=request.limit_price_krw,
    )
    if refusal is not None:
        return Decision(refusal=refusal)
    return Decision(target_broker_order_id=target.broker_order_id)


def decide(
    request: Child,
    *,
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    now: datetime,
    kill_mode: KillMode | None,
    forwarder_accounts: frozenset[str],
    allow_live_kis: bool = False,
    allow_live_toss: bool = False,
) -> Decision:
    """Refuse or allow one new child request.

    A cancel does not consult expiry, kill state or caps: it only ever reduces
    exposure, and a stuck working order is the worse failure. ``kill_mode`` is
    None only for a cancel, which never reads it.
    """
    live_kis = (
        allow_live_kis
        and intent.account == "kis_live"
        and intent.schema_version == 3
        and intent.level_plan_id is not None
    )
    # hk 8463: the Toss live US account takes the same live rules (a level plan
    # v3 intent, no amend, the account's own stage-one bound in whole cents).
    live_toss = (
        allow_live_toss
        and intent.account == "toss_live"
        and intent.schema_version == 3
        and intent.level_plan_id is not None
    )
    live = live_kis or live_toss
    if intent.account not in MOCK_ACCOUNTS and not live:
        return Decision(refusal=Refusal.ACCOUNT_NOT_MOCK)

    if intent.account == "alpaca_paper":
        if intent.schema_version != 3 or intent.level_plan_id is None:
            return Decision(refusal=Refusal.ACCOUNT_NOT_MOCK)
        if isinstance(request, AmendChild):
            return Decision(refusal=Refusal.AMEND_UNSUPPORTED_FOR_ACCOUNT)
        if isinstance(request, SubmitChild) and (
            request.idempotency_key != f"lps:{intent.intent_id}"
            or request.quantity != intent.max_quantity
        ):
            return Decision(refusal=Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT)

    if intent.account not in forwarder_accounts:
        return Decision(refusal=Refusal.FORWARDER_UNAVAILABLE)

    by_key = {child.idempotency_key: child for child in children}
    if isinstance(request, CancelChild):
        return _decide_cancel(request, by_key)

    if live:
        from app.services.execution_intent_gateway.live_limits import (
            within_stage_one_limit,
        )

        if isinstance(request, AmendChild):
            return Decision(refusal=Refusal.AMEND_UNSUPPORTED_FOR_ACCOUNT)
        if len(request.idempotency_key) > 40:
            return Decision(refusal=Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT)
        if not within_stage_one_limit(
            intent.account,
            quantity=request.quantity,
            price=Decimal(request.limit_price_krw),
        ):
            return Decision(refusal=Refusal.STAGE_ONE_CAP_EXCEEDED)

    if now >= intent.expires_at:
        return Decision(refusal=Refusal.AUTHORIZATION_EXPIRED)
    if kill_mode is not KillMode.ACTIVE:
        return Decision(refusal=Refusal.SUBMISSIONS_KILLED)
    if not _price_within_bound(intent, request.limit_price_krw):
        return Decision(refusal=Refusal.PRICE_OUTSIDE_BOUND)

    if isinstance(request, AmendChild):
        return _decide_amend(request, intent, children, by_key)

    return Decision(
        refusal=_caps_refusal(
            intent,
            children=children,
            root=request.idempotency_key,
            quantity=request.quantity,
            price=request.limit_price_krw,
        )
    )

"""hk 5421: one Kiwoom mock account shared by several strategy sleeves.

The operator cannot open more mock accounts, so one Kiwoom mock account (KR, and
separately the US one) carries several strategies. Each strategy is a sleeve
(ROB-1470): its own budget, its own orders (rungs of proposals tagged with the
sleeve) and the fills attributed to those orders (hk 5529). This module adds the
two checks a shared account needs at the send boundary, under the account lock
the place recorder holds (``KiwoomMockPlaceRecorder.account_exclusive``):

* **Exit quantity.** A sell may only close the seller's own quantity in the
  symbol: the sleeve's attributed holding minus its own sells still at the
  broker. A sell never reaches into another sleeve's quantity. An order with no
  sleeve may not sell a symbol any sleeve has a stake in, because the account's
  holding cannot say which part is unsleeved.
* **Virtual budget.** A sleeve buy is refused when the sleeve's cash used plus
  this order would pass its budget, or when used cannot be measured. The
  dispatch gate already demotes such a proposal to a card; this re-measures at
  the send, when other orders of the same sleeve may have gone out since.

When the split of a symbol between owners cannot be proven -- an order whose
outcome is unknown, a fill the ledger has not booked, a fill that could not be
tied to a rung, a sleeve that sold more than it bought, or sleeves claiming more
than the broker holds -- every sell of that symbol is refused
(``exit_attribution_unproven``). The fallback for such a symbol is a separate
account, not a guess.

Everything here except :func:`load_symbol_stakes` is pure.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order_proposals import OrderProposal, OrderProposalRung
from app.models.strategy_sleeves import KiwoomMockSleeveSend, StrategySleeve
from app.services.kiwoom_mock_order_ledger_service import (
    account_profile,
    place_outcomes_for_idempotency_keys,
)
from app.services.order_send_intent_service import OrderSendIntentService
from app.services.strategy_sleeves.book import (
    OPEN_ORDER_STATES,
    SleeveFill,
    SleeveOrder,
    compute_sleeve_book,
)
from app.services.strategy_sleeves.store import (
    current_version,
    load_sleeve_inputs,
    sleeve_symbol,
)

ZERO = Decimal("0")

#: The accounts whose place path runs these checks.
SHARED_ACCOUNT_MODES = frozenset({"kiwoom_mock", "kiwoom_mock_us"})


class SharedAccountRefusal(StrEnum):
    """Why the send boundary refused an order on a shared account (closed)."""

    SLEEVE_NOT_ON_ACCOUNT = "sleeve_not_on_account"
    SLEEVE_NOT_LIVE = "sleeve_not_live"
    SLEEVE_BUDGET_EXCEEDED = "sleeve_budget_exceeded"
    SLEEVE_USED_UNMEASURED = "sleeve_used_unmeasured"
    SYMBOL_OWNED_BY_SLEEVE = "symbol_owned_by_sleeve"
    EXIT_ATTRIBUTION_UNPROVEN = "exit_attribution_unproven"
    EXIT_EXCEEDS_SLEEVE_QUANTITY = "exit_exceeds_sleeve_quantity"
    SLEEVE_EXIT_UNSUPPORTED = "sleeve_exit_unsupported"
    SLEEVE_SEND_UNRECORDED = "sleeve_send_unrecorded"
    UNREADABLE = "shared_account_unreadable"
    ACCOUNT_LOCK_UNAVAILABLE = "account_lock_unavailable"


#: Accounts where a sleeve may not open a position: its fills are not booked
#: yet (hk 4754 ``deferred_fill_booking``), so the sleeve could never prove a
#: holding to sell. Sleeve buys stay refused there until fill booking exists.
SLEEVE_BUY_UNSUPPORTED: dict[str, str] = {"kiwoom_mock_us": "us_fills_not_booked"}


@dataclass(frozen=True)
class SleeveBinding:
    """The sleeve an order is sent for, and the rung being sent now.

    ``rung_id`` is excluded from the sleeve's open orders: the rung is already in
    ``submitting`` when the place path runs, and counting it would count the
    order being checked twice.
    """

    sleeve_id: int
    rung_id: int | None = None
    #: The proposal-local rung index the send key used before hk 5421.
    legacy_rung: int | str | None = None


def sleeve_rung_discriminator(rung: int | str | None, rung_id: int) -> str:
    """Send discriminator of a sleeve rung: its index and its own row id.

    The proposal-local index repeats across proposals, so two sleeves placing
    the same order on the same day would share a send key and a correlation
    id. The rung's row id is unique, so the key names exactly one rung.
    """
    index = "" if rung is None else str(rung)
    return f"{index}:r{int(rung_id)}"


@dataclass(frozen=True)
class SleeveStake:
    """One sleeve's position in one symbol of the shared account."""

    sleeve_id: int
    state: str | None
    budget_cap: Decimal | None
    #: Attributed buys minus attributed sells in the symbol.
    held: Decimal
    #: Remaining quantity of the sleeve's own sells still at the broker.
    open_sell: Decimal
    #: Sleeve-wide cash used (the rung being sent excluded); ``None`` = unknown.
    used: Decimal | None
    #: Holds, has an open order in, or cannot prove its quantity in the symbol.
    has_stake: bool
    #: Why the sleeve's quantity in the symbol cannot be proven (empty = proven).
    unproven: tuple[str, ...] = ()


@dataclass(frozen=True)
class SharedAccountVerdict:
    allowed: bool
    refusal: SharedAccountRefusal | None = None
    details: dict[str, str] = field(default_factory=dict)


def _text(value: Decimal) -> str:
    normalized = format(value.normalize(), "f")
    return normalized.rstrip("0").rstrip(".") if "." in normalized else normalized


def symbol_stake(
    *,
    sleeve_id: int,
    state: str | None,
    budget_cap: Decimal | None,
    orders: Sequence[SleeveOrder],
    fills: Sequence[SleeveFill],
    unattributed_rungs: Collection[int],
    symbol: str,
    exclude_rung_id: int | None,
) -> SleeveStake:
    """Fold one sleeve's orders and fills into its stake in ``symbol``. Pure."""
    kept = [order for order in orders if order.rung_id != exclude_rung_id]
    book = compute_sleeve_book(
        orders=kept, fills=fills, marks={}, unattributed_rungs=unattributed_rungs
    )
    in_symbol = [order for order in kept if order.symbol == symbol]
    symbol_rungs = {order.rung_id for order in in_symbol}

    booked: dict[int, Decimal] = defaultdict(lambda: ZERO)
    held = ZERO
    for fill in fills:
        if fill.symbol != symbol or fill.quantity <= 0 or fill.price <= 0:
            continue
        booked[fill.rung_id] += fill.quantity
        held += fill.quantity if fill.side == "buy" else -fill.quantity

    reasons: set[str] = set()
    if symbol_rungs & set(unattributed_rungs):
        reasons.add("fill_unattributed")
    if any(o.fill_unproven and o.symbol in {symbol, ""} for o in kept):
        reasons.add("fill_unproven")
    open_sell = ZERO
    has_open = False
    for order in in_symbol:
        got = booked[order.rung_id]
        if order.state == "unverified":
            reasons.add("order_outcome_unknown")
        if order.state in OPEN_ORDER_STATES:
            has_open = True
            if order.side == "sell":
                open_sell += max(order.quantity - got, ZERO)
        reported = order.rung_filled_qty
        if reported is not None and reported > got:
            reasons.add("fill_not_booked")
        if order.state == "filled" and reported is None and got <= 0:
            reasons.add("fill_not_booked")
    if held < 0:
        reasons.add("sold_more_than_bought")
    return SleeveStake(
        sleeve_id=sleeve_id,
        state=state,
        budget_cap=budget_cap,
        held=held,
        open_sell=open_sell,
        used=book.used,
        has_stake=bool(held != 0 or has_open or reasons),
        unproven=tuple(sorted(reasons)),
    )


def decide_shared_account_order(
    *,
    account_mode: str,
    side: str,
    quantity: Decimal,
    order_notional: Decimal | None,
    binding: SleeveBinding | None,
    stakes: Sequence[SleeveStake],
    broker_quantity: Decimal | None,
) -> SharedAccountVerdict:
    """The send-boundary verdict for one order on a shared account. Pure.

    ``stakes`` holds every sleeve of the account, each measured in the order's
    symbol. ``broker_quantity`` is the account's holding of the symbol as the
    preflight just read it (``None`` when the market has no account read).
    """
    by_id = {stake.sleeve_id: stake for stake in stakes}
    if binding is None:
        if side != "sell":
            return SharedAccountVerdict(True)
        owners = sorted(stake.sleeve_id for stake in stakes if stake.has_stake)
        if owners:
            return SharedAccountVerdict(
                False,
                SharedAccountRefusal.SYMBOL_OWNED_BY_SLEEVE,
                {"owner_sleeve_ids": ",".join(map(str, owners))},
            )
        return SharedAccountVerdict(True)

    own = by_id.get(binding.sleeve_id)
    if own is None:
        return SharedAccountVerdict(
            False,
            SharedAccountRefusal.SLEEVE_NOT_ON_ACCOUNT,
            {"sleeve_id": str(binding.sleeve_id)},
        )
    details = {"sleeve_id": str(own.sleeve_id)}
    if side == "buy":
        unsupported = SLEEVE_BUY_UNSUPPORTED.get(account_mode)
        if unsupported is not None:
            return SharedAccountVerdict(
                False,
                SharedAccountRefusal.SLEEVE_EXIT_UNSUPPORTED,
                {**details, "reason": unsupported},
            )
        if own.state != "live":
            return SharedAccountVerdict(
                False,
                SharedAccountRefusal.SLEEVE_NOT_LIVE,
                {**details, "sleeve_state": str(own.state)},
            )
        if own.used is None or order_notional is None or own.budget_cap is None:
            return SharedAccountVerdict(
                False, SharedAccountRefusal.SLEEVE_USED_UNMEASURED, details
            )
        used_after = own.used + order_notional
        details.update(
            sleeve_used=_text(own.used),
            sleeve_order_notional=_text(order_notional),
            sleeve_used_after=_text(used_after),
            sleeve_budget_cap=_text(own.budget_cap),
        )
        if used_after > own.budget_cap:
            return SharedAccountVerdict(
                False, SharedAccountRefusal.SLEEVE_BUDGET_EXCEEDED, details
            )
        return SharedAccountVerdict(True, None, details)

    unproven = [stake for stake in stakes if stake.unproven]
    if unproven:
        return SharedAccountVerdict(
            False,
            SharedAccountRefusal.EXIT_ATTRIBUTION_UNPROVEN,
            {
                **details,
                "unproven": ";".join(
                    f"{stake.sleeve_id}:{','.join(stake.unproven)}"
                    for stake in sorted(unproven, key=lambda s: s.sleeve_id)
                ),
            },
        )
    available = own.held - own.open_sell
    details.update(
        sleeve_held=_text(own.held),
        sleeve_open_sell=_text(own.open_sell),
        sleeve_available=_text(available),
        requested=_text(quantity),
    )
    if quantity > available:
        return SharedAccountVerdict(
            False, SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY, details
        )
    if broker_quantity is not None:
        claimed = sum((stake.held for stake in stakes), ZERO)
        if claimed > broker_quantity:
            return SharedAccountVerdict(
                False,
                SharedAccountRefusal.EXIT_ATTRIBUTION_UNPROVEN,
                {
                    **details,
                    "unproven": "sleeves_exceed_broker",
                    "sleeves_held": _text(claimed),
                    "broker_quantity": _text(broker_quantity),
                },
            )
    return SharedAccountVerdict(True, None, details)


async def try_shared_account_lock(session: AsyncSession, *, key: str) -> bool:
    """Try the shared-account advisory lock once; it lasts to transaction end."""
    return bool(
        await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": key},
        )
    )


async def record_sleeve_send(
    session: AsyncSession,
    *,
    account_mode: str,
    sleeve_id: int,
    rung_id: int,
    client_order_id: str,
    symbol: str,
    side: str,
    quantity: Decimal,
    price: Decimal | None,
) -> None:
    """Insert the sleeve send record; a retry of the same key keeps the first."""
    await session.execute(
        pg_insert(KiwoomMockSleeveSend)
        .values(
            account_mode=account_mode,
            sleeve_id=int(sleeve_id),
            rung_id=int(rung_id),
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
        )
        .on_conflict_do_nothing(index_elements=["client_order_id"])
    )


@dataclass(frozen=True)
class SendEvidence:
    """What the account knows about one sleeve order outside the proposal rung."""

    rung_id: int
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal | None
    #: Status of the order's own place ledger row, ``None`` when there is none.
    ledger_status: str | None
    ledger_filled: Decimal | None
    #: The send reservation is still held (the order may be at the broker).
    reserved: bool


#: Place-ledger status -> the rung state the sleeve book reads.
_LEDGER_STATE: dict[str, str] = {
    "accepted": "resting",
    "pending": "resting",
    "partial": "partially_filled",
    "filled": "filled",
    "cancelled": "cancelled",
    "expired": "cancelled",
    "rejected": "rejected",
}


def order_state_from_evidence(evidence: SendEvidence) -> tuple[str, Decimal | None]:
    """The state and filled quantity a send's own evidence proves. Pure.

    The place ledger row is what the reconciler keeps current (an expired DAY
    order is ``expired`` there while its rung may still read ``resting``). No row
    while the reservation is kept means the outcome is unknown; no row and no
    reservation means the send was released as provably not sent. Any status
    that is not a plain lifecycle step (uncertain, replaced, anomaly, manual
    review) is unknown.
    """
    if evidence.ledger_status is None:
        return ("unverified", None) if evidence.reserved else ("rejected", None)
    state = _LEDGER_STATE.get(evidence.ledger_status, "unverified")
    if state == "rejected":
        return state, None
    filled = evidence.ledger_filled
    if state == "cancelled" and filled is None:
        filled = ZERO
    return state, filled


def apply_send_evidence(
    orders: Sequence[SleeveOrder], evidence: Sequence[SendEvidence]
) -> list[SleeveOrder]:
    """Overlay each send's own evidence on the sleeve's orders. Pure.

    A rung whose state the approval transaction has not committed yet still
    reads ``pending_approval``; its send evidence wins. A send whose rung is not
    among the orders at all is added as an order of its own.
    """
    by_rung = {item.rung_id: item for item in evidence}
    result: list[SleeveOrder] = []
    for order in orders:
        item = by_rung.pop(order.rung_id, None)
        if item is None:
            result.append(order)
            continue
        state, filled = order_state_from_evidence(item)
        result.append(replace(order, state=state, rung_filled_qty=filled))
    for item in by_rung.values():
        state, filled = order_state_from_evidence(item)
        result.append(
            SleeveOrder(
                proposal_pk=0,
                rung_id=item.rung_id,
                symbol=item.symbol,
                side=item.side,
                state=state,
                quantity=item.quantity,
                limit_price=item.price,
                notional=None,
                rung_filled_qty=filled,
            )
        )
    return result


def needs_stakes(*, side: str, binding: SleeveBinding | None) -> bool:
    """Only a sleeve order or an unsleeved sell needs the sleeves read."""
    return binding is not None or side == "sell"


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except ArithmeticError:
        return None
    return parsed if parsed.is_finite() else None


async def _send_evidence(
    session: AsyncSession, sleeve: StrategySleeve
) -> list[SendEvidence]:
    """Every send of the sleeve known outside its rungs, with its own outcome.

    Two sources name a send's key: the sleeve send record (written before the
    POST, committed) and the rung's own idempotency key (set once the approval
    commits). Both are resolved against the sleeve's account only.
    """
    sends = (
        await session.execute(
            select(KiwoomMockSleeveSend).where(
                KiwoomMockSleeveSend.sleeve_id == sleeve.id,
                KiwoomMockSleeveSend.account_mode == sleeve.account_mode,
            )
        )
    ).scalars()
    by_key: dict[str, tuple[int, str, str, Decimal, Decimal | None]] = {}
    for send in sends:
        by_key[send.client_order_id] = (
            int(send.rung_id),
            sleeve_symbol(send.symbol, sleeve.market),
            send.side,
            Decimal(send.quantity),
            _decimal(send.price),
        )
    rung_rows = await session.execute(
        select(
            OrderProposalRung.id,
            OrderProposalRung.idempotency_key,
            OrderProposalRung.side,
            OrderProposalRung.quantity,
            OrderProposalRung.limit_price,
            OrderProposal.symbol,
        )
        .join(OrderProposal, OrderProposalRung.proposal_pk == OrderProposal.id)
        .where(
            OrderProposal.sleeve_id == sleeve.id,
            OrderProposalRung.idempotency_key.is_not(None),
        )
    )
    for rung_id, key, side, quantity, price, symbol in rung_rows.all():
        text_key = str(key or "").strip()
        if text_key and text_key not in by_key:
            by_key[text_key] = (
                int(rung_id),
                sleeve_symbol(symbol, sleeve.market),
                side,
                Decimal(quantity),
                _decimal(price),
            )
    if not by_key:
        return []
    keys = sorted(by_key)
    outcomes = {
        str(row.idempotency_key): (row.status, _decimal(row.filled_qty))
        for row in await place_outcomes_for_idempotency_keys(
            session, account_mode=sleeve.account_mode, idempotency_keys=keys
        )
    }
    reserved = await OrderSendIntentService(session).existing_keys(
        account_scope=account_profile(sleeve.account_mode).reservation_scope,
        idempotency_keys=keys,
    )
    evidence: list[SendEvidence] = []
    for key, (rung_id, symbol, side, quantity, price) in by_key.items():
        status, filled = outcomes.get(key, (None, None))
        evidence.append(
            SendEvidence(
                rung_id=rung_id,
                symbol=symbol,
                side=side,
                quantity=quantity,
                price=price,
                ledger_status=None if status is None else str(status),
                ledger_filled=filled,
                reserved=key in reserved,
            )
        )
    return evidence


async def load_symbol_stakes(
    session: AsyncSession,
    *,
    account_mode: str,
    market: str,
    symbol: str,
    exclude_rung_id: int | None,
) -> list[SleeveStake]:
    """Every sleeve of the account, measured in ``symbol`` (read only)."""
    result = await session.execute(
        select(StrategySleeve)
        .where(
            StrategySleeve.account_mode == account_mode,
            StrategySleeve.market == market,
        )
        .order_by(StrategySleeve.id)
    )
    key = sleeve_symbol(symbol, market)
    stakes: list[SleeveStake] = []
    for sleeve in result.scalars().all():
        version = await current_version(session, sleeve.id)
        inputs = await load_sleeve_inputs(session, sleeve)
        orders = apply_send_evidence(
            inputs.orders, await _send_evidence(session, sleeve)
        )
        stakes.append(
            symbol_stake(
                sleeve_id=int(sleeve.id),
                state=None if version is None else version.state,
                budget_cap=None if version is None else version.budget_cap,
                orders=orders,
                fills=inputs.fills,
                unattributed_rungs=inputs.unattributed_rungs,
                symbol=key,
                exclude_rung_id=exclude_rung_id,
            )
        )
    return stakes

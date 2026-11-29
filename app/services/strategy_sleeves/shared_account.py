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
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.strategy_sleeves import StrategySleeve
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
    UNREADABLE = "shared_account_unreadable"
    ACCOUNT_LOCK_UNAVAILABLE = "account_lock_unavailable"


@dataclass(frozen=True)
class SleeveBinding:
    """The sleeve an order is sent for, and the rung being sent now.

    ``rung_id`` is excluded from the sleeve's open orders: the rung is already in
    ``submitting`` when the place path runs, and counting it would count the
    order being checked twice.
    """

    sleeve_id: int
    rung_id: int | None = None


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


async def acquire_shared_account_lock(
    session: AsyncSession, *, key: str, timeout: str
) -> None:
    """Take the shared-account advisory lock for the rest of the transaction.

    The wait is bounded by ``lock_timeout`` (a literal like ``"30s"``); the
    caller turns any failure into a refusal before anything is sent.
    """
    if not timeout or not timeout[:-1].isdigit() or timeout[-1] not in "sm":
        raise ValueError(f"invalid lock timeout {timeout!r}")
    await session.execute(text(f"SET LOCAL lock_timeout = '{timeout}'"))
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": key},
    )


def needs_stakes(*, side: str, binding: SleeveBinding | None) -> bool:
    """Only a sleeve order or an unsleeved sell needs the sleeves read."""
    return binding is not None or side == "sell"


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
        stakes.append(
            symbol_stake(
                sleeve_id=int(sleeve.id),
                state=None if version is None else version.state,
                budget_cap=None if version is None else version.budget_cap,
                orders=inputs.orders,
                fills=inputs.fills,
                unattributed_rungs=inputs.unattributed_rungs,
                symbol=key,
                exclude_rung_id=exclude_rung_id,
            )
        )
    return stakes

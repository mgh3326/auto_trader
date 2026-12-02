"""KIS mock strategy exits bound to immutable acquisition intents (hk 8078)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
)

if TYPE_CHECKING:
    from app.schemas.execution_intent import SubmitChild
    from app.services.execution_intent_gateway.level_plan_source import (
        PriorIntent,
        SqlLevelPlanSource,
    )


@dataclass(frozen=True, slots=True)
class CostFill:
    ledger_id: int
    filled_at: datetime
    quantity: int
    price: Decimal
    fee: Decimal | None
    execution_time_proven: bool = False


@runtime_checkable
class CostFillReader(Protocol):
    async def read_cost_fills(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> tuple[CostFill, ...] | None: ...


@dataclass(frozen=True, slots=True)
class ExitLotProof:
    """The quantity is proven. The cost may still lack fee evidence."""

    unit_cost: Decimal | None


class KisAttributedExitReader:
    """Read a send's committed journal history while the v3 plan lock is held."""

    def __init__(
        self,
        source: SqlLevelPlanSource,
        fills: CostFillReader,
        *,
        account_ref: Callable[[], str | None],
    ) -> None:
        self._source = source
        self._fills = fills
        self._account_ref = account_ref

    async def __call__(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ExitLotProof | None:
        if (
            intent.plan_account_ref is None
            or intent.plan_account_ref != self._account_ref()
            or intent.plan_venue is None
        ):
            return None
        history = await self._source.other_intents(
            account_ref=intent.plan_account_ref,
            symbol=intent.symbol,
            venue=intent.plan_venue,
            exclude=None,
        )
        return await read_exit_lot_proof(
            self._fills,
            intent=intent,
            history=history,
            quantity=request.quantity,
            current_send_key=request.idempotency_key,
        )


@dataclass(slots=True)
class _Lot:
    acquisition: UUID
    fill: CostFill
    remaining: int


async def read_exit_lot_proof(
    reader: CostFillReader,
    *,
    intent: IntentSnapshot,
    history: Sequence[PriorIntent],
    quantity: int,
    current_send_key: str | None = None,
) -> ExitLotProof | None:
    """Prove coverage of exactly this quantity, using fills in execution order.

    Past sell fills debit only the acquisitions named by their own intent.
    Expand overlapping references so a prior sell that an older acquisition
    could have covered doesn't incorrectly debit a newer one.
    """
    refs = set(intent.acquisition_intent_ids)
    if not refs or quantity <= 0 or intent.side != "sell":
        return None
    for prior in history:
        if prior.intent.intent_id != intent.intent_id:
            continue
        if prior.intent != intent or (
            current_send_key is not None
            and not any(
                child.idempotency_key == current_send_key
                and child.action == "submit"
                and child.quantity == quantity
                and child.state == "sending"
                for child in prior.children
            )
        ):
            return None
        break
    else:
        if current_send_key is not None:
            return None

    exits = [
        prior
        for prior in history
        if prior.intent.side == "sell"
        and prior.intent.acquisition_intent_ids
        and any(child.state not in NEVER_SENT_STATES for child in prior.children)
    ]
    relevant_exits: list[PriorIntent] = []
    relevant_refs = set(refs)
    while exits:
        overlapping = [
            prior
            for prior in exits
            if relevant_refs.intersection(prior.intent.acquisition_intent_ids)
        ]
        if not overlapping:
            break
        for prior in overlapping:
            exits.remove(prior)
            relevant_exits.append(prior)
            relevant_refs.update(prior.intent.acquisition_intent_ids)

    acquisitions = [
        prior for prior in history if prior.intent.intent_id in relevant_refs
    ]
    if {prior.intent.intent_id for prior in acquisitions} != relevant_refs:
        return None

    events: list[tuple[PriorIntent, CostFill]] = []
    seen_fills: set[int] = set()
    for prior in acquisitions + relevant_exits:
        bound = prior.intent
        if (
            bound.account != intent.account
            or bound.plan_account_ref != intent.plan_account_ref
            or bound.symbol != intent.symbol
            or bound.venue != intent.venue
            or bound.strategy != intent.strategy
            or bound.schema_version != 3
            or (bound.intent_id in relevant_refs and bound.side != "buy")
        ):
            return None
        children = tuple(
            child
            for child in prior.children
            if child.state not in NEVER_SENT_STATES
            and not (
                bound.intent_id == intent.intent_id
                and child.idempotency_key == current_send_key
            )
        )
        fills = await reader.read_cost_fills(bound, children)
        if fills is None or (bound.side == "buy" and not fills):
            return None
        for fill in fills:
            if fill.ledger_id in seen_fills:
                return None
            seen_fills.add(fill.ledger_id)
            events.append((prior, fill))

    acquisition_fills = [fill for prior, fill in events if prior.intent.side == "buy"]
    earliest_acquisition = (
        min(fill.filled_at for fill in acquisition_fills)
        if all(fill.execution_time_proven for fill in acquisition_fills)
        else None
    )
    for prior in history:
        bound = prior.intent
        if (
            bound.side != "sell"
            or bound.acquisition_intent_ids
            or bound.account != intent.account
            or bound.plan_account_ref != intent.plan_account_ref
            or bound.symbol != intent.symbol
            or bound.venue != intent.venue
        ):
            continue
        children = tuple(
            child for child in prior.children if child.state not in NEVER_SENT_STATES
        )
        if not children:
            continue
        fills = await reader.read_cost_fills(bound, children)
        if fills is None or any(
            earliest_acquisition is None
            or not sale.execution_time_proven
            or sale.filled_at >= earliest_acquisition
            for sale in fills
        ):
            return None

    lots: list[_Lot] = []
    for prior, fill in sorted(
        events, key=lambda event: (event[1].filled_at, event[1].ledger_id)
    ):
        bound = prior.intent
        if bound.side == "buy":
            lots.append(_Lot(bound.intent_id, fill, fill.quantity))
            continue
        remaining = fill.quantity
        for lot in lots:
            if lot.acquisition in bound.acquisition_intent_ids:
                matched = min(remaining, lot.remaining)
                lot.remaining -= matched
                remaining -= matched
                if remaining == 0:
                    break
        if remaining:
            return None

    remaining = quantity
    cost = Decimal(0)
    fee_proven = True
    for lot in lots:
        if lot.acquisition not in refs or lot.remaining == 0:
            continue
        matched = min(lot.remaining, remaining)
        fee_proven &= lot.fill.fee is not None
        cost += matched * (
            lot.fill.price + (lot.fill.fee or 0) / Decimal(lot.fill.quantity)
        )
        remaining -= matched
        if remaining == 0:
            return ExitLotProof(cost / quantity if fee_proven else None)
    return None

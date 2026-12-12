"""hk 8793 — resolve unknown ``binance_spot_demo`` children from the broker's evidence.

A child that is ``sending`` or ``uncertain`` may or may not be an order at Binance. The
only way out is the way hk 8701 uses: look the order up by its client order id and read
``myTrades`` (``SpotDemoOrderService.reconcile``). This module never sends, cancels or
amends, never resends a key, and never treats "not found" or a failed read as proof of
anything beyond what hk 8701's own absence rule proves (an age of at least ten minutes
and no symbol trade since the send).

What it records:

* the order's fill, through hk 8701's ledger booking (evidence-first);
* for a ``sending`` child only: ``accepted`` when the ledger row carries the broker's
  order id, ``not_sent`` when hk 8701 proved absence (or no ledger row was ever claimed
  and the child is old enough that the claim cannot still be in flight);
* an ``uncertain`` child is never rewritten: the journal is immutable once it left
  ``sending``, and the hk 8701 ledger state is the authority the next issue reads.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.schemas.execution_intent import BINANCE_DEMO_ACCOUNT, e8_to_usdt
from app.services.execution_intent_gateway.binance_demo_forwarder import (
    intent_key_of,
    time_in_force,
)
from app.services.execution_intent_gateway.binance_demo_store import BinanceDemoStore
from app.services.execution_intent_gateway.decisions import ChildState
from app.services.execution_intent_gateway.store import _intent_snapshot

#: A ``sending`` child older than this with no ledger row cannot still be mid-claim.
STALE_UNCLAIMED_AGE: Final = timedelta(minutes=10)

ReconcileFn = Callable[..., Awaitable[dict[str, Any]]]
BrokerIdReader = Callable[[str], Awaitable[str | None]]

#: Reconcile reasons that prove the order exists (found at the broker).
_FOUND_ACTIONS: Final = frozenset({"record_submitted", "record_filled"})
_FOUND_REASONS: Final = frozenset({"order_still_open"})


@dataclass(frozen=True, slots=True)
class Resolution:
    child_id: int
    key: str
    state_before: str
    client_order_id: str | None
    outcome: str
    detail: dict[str, Any]


def client_order_id_for(
    *,
    intent: Any,
    child_key: str,
    quantity: Decimal,
    price: Decimal,
    created_at: datetime,
) -> str:
    """The hk 8701 client order id of a child that left no ``result`` (a crash)."""
    from app.services.brokers.binance.spot_demo.mcp_orders import (
        derive_client_order_id,
        normalize_intent,
    )

    canonical = normalize_intent(
        symbol=intent.symbol,
        side=intent.side.upper(),
        order_type="LIMIT",
        qty=quantity,
        price=price,
        time_in_force=time_in_force(intent),
        intent_key=intent_key_of(child_key),
    ).canonical()
    return derive_client_order_id(canonical, now=created_at)


async def _ledger_broker_id(session: AsyncSession, client_order_id: str) -> str | None:
    value = await session.scalar(
        text(
            "SELECT broker_order_id FROM public.binance_demo_order_ledger"
            " WHERE client_order_id = :cid"
        ),
        {"cid": client_order_id},
    )
    return str(value) if value else None


async def resolve_unknown_children(
    session_factory: Callable[[], AsyncSession],
    reconcile: ReconcileFn,
    *,
    now: datetime | None = None,
    apply: bool = False,
    limit: int = 50,
) -> list[Resolution]:
    """Reconcile every unknown submit child once. ``apply=False`` writes nothing."""
    moment = now or datetime.now(UTC)
    store = BinanceDemoStore(session_factory)
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = (
            await session.execute(
                select(ExecutionChildRequest, ExecutionIntent)
                .join(
                    ExecutionIntent,
                    ExecutionIntent.id == ExecutionChildRequest.intent_id,
                )
                .where(
                    ExecutionIntent.account == BINANCE_DEMO_ACCOUNT,
                    ExecutionChildRequest.action == "submit",
                    ExecutionChildRequest.state.in_(("sending", "uncertain")),
                )
                .order_by(ExecutionChildRequest.id)
                .limit(limit)
            )
        ).all()
        pairs = [
            (
                child.id,
                child.state,
                child.idempotency_key,
                child.created_at,
                child.result,
                Decimal(child.quantity_decimal or 0),
                Decimal(e8_to_usdt(int(child.limit_price_krw or 0))),
                _intent_snapshot(intent),
            )
            for child, intent in rows
        ]
        await session.rollback()
    out: list[Resolution] = []
    for child_id, state, key, created_at, result, quantity, price, intent in pairs:
        cid = (
            (result or {}).get("client_order_id") if isinstance(result, dict) else None
        )
        if not cid:
            cid = client_order_id_for(
                intent=intent,
                child_key=key,
                quantity=quantity,
                price=price,
                created_at=created_at,
            )
        answer = await reconcile(client_order_id=cid, dry_run=not apply, confirm=apply)
        out.append(
            await _apply(
                store,
                session_factory,
                answer,
                child_id=child_id,
                key=key,
                state=state,
                cid=cid,
                created_at=created_at,
                now=moment,
                apply=apply,
            )
        )
    return out


async def _apply(
    store: BinanceDemoStore,
    session_factory: Callable[[], AsyncSession],
    answer: dict[str, Any],
    *,
    child_id: int,
    key: str,
    state: str,
    cid: str,
    created_at: datetime,
    now: datetime,
    apply: bool,
) -> Resolution:
    def done(outcome: str, **detail: Any) -> Resolution:
        return Resolution(child_id, key, state, cid, outcome, detail)

    if answer.get("error_code") == "not_in_ledger":
        # No claim was ever committed. Only an old ``sending`` row proves no order.
        if state == "sending" and now - created_at >= STALE_UNCLAIMED_AGE:
            if apply:
                await store.finish(
                    child_id,
                    state=ChildState.NOT_SENT,
                    broker_order_id=None,
                    result={"status": "not_sent", "resolver": "no_ledger_row"},
                    now=now,
                    refusal_reason="lower_guard_refused",
                )
            return done("not_sent_no_ledger_row")
        return done("unresolved", reason="not_in_ledger")
    if not answer.get("success"):
        return done("unresolved", reason=str(answer.get("error_code") or "read_failed"))
    rows = answer.get("results") or []
    first = rows[0] if rows and isinstance(rows[0], dict) else {}
    action, reason = first.get("action"), first.get("reason")
    detail = {k: first[k] for k in ("action", "reason", "broker_status") if k in first}
    if action == "record_cancelled" and state == "sending":
        if apply and first.get("applied"):
            await store.finish(
                child_id,
                state=ChildState.NOT_SENT,
                broker_order_id=None,
                result={"status": "not_sent", "resolver": str(reason)},
                now=now,
                refusal_reason="lower_guard_refused",
            )
        return done("not_sent_absent_at_broker", **detail)
    if action in _FOUND_ACTIONS or reason in _FOUND_REASONS:
        if state == "sending" and apply:
            async with session_factory() as session:
                broker_id = await _ledger_broker_id(session, cid)
                await session.rollback()
            if broker_id:
                await store.finish(
                    child_id,
                    state=ChildState.ACCEPTED,
                    broker_order_id=broker_id,
                    result={"status": "accepted", "resolver": "order_lookup"},
                    now=now,
                )
        return done("found_at_broker", **detail)
    return done("unresolved", **detail)

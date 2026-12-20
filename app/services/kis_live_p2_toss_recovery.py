"""Recover journaled P2 Toss legs through Toss order evidence (hk 7435).

Mirrors ``kis_live_p2_recovery``: a lost ACK is bound only through the
pilot's own deterministic clientOrderId, terminal states need positive broker
evidence, an open order is cancelled once between the new-order and cancel
cutoffs, and nothing is ever resent.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.services import kis_live_p2_toss_adapter as toss
from app.services.kis_live_p2_evidence import OrderClaim, session_deadlines
from app.services.kis_live_p2_journal import PilotEvent, PilotJournal, payload_quantity


@dataclass(frozen=True, slots=True)
class TossReadback:
    status: Literal[
        "open", "filled", "cancelled", "rejected", "replaced", "partial_fill"
    ]
    order_time: str
    fill_price: int | None = None
    execution: dict[str, Any] | None = None
    filled_qty: int | None = None


def _positive_whole_fill(value: Any, quantity: int) -> int | None:
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    if value != value.to_integral_value():
        return None
    parsed = int(value)
    return parsed if 0 < parsed <= quantity else None


def _ordered_at(order: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(order.ordered_at))
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def _matches_claim(claim: OrderClaim, cid: str, order: Any) -> bool:
    return (
        order.symbol == claim.symbol
        and str(order.side).upper() == claim.side.upper()
        and str(order.order_type).upper() == "LIMIT"
        and order.price == Decimal(claim.price)
        and order.quantity == Decimal(claim.quantity)
        and order.client_order_id in (None, cid)
    )


def bind_lost_ack(claim: OrderClaim, cid: str, orders: list[Any]) -> str | None:
    """The single Toss order carrying the pilot clientOrderId, else ``None``."""
    found = [order for order in orders if order.client_order_id == cid]
    if len(found) != 1:
        return None
    order = found[0]
    ordered_at = _ordered_at(order)
    if (
        not _matches_claim(claim, cid, order)
        or ordered_at is None
        or not claim.sent_from.replace(microsecond=0)
        <= ordered_at
        <= claim.sent_through
        or toss.SAFE_ORDER_ID.fullmatch(order.order_id) is None
    ):
        return None
    return order.order_id


def read_toss_order(
    claim: OrderClaim, cid: str, order_id: str, order: Any
) -> TossReadback | None:
    """Require the bound order identity and positive terminal evidence."""
    if order.order_id != order_id or not _matches_claim(claim, cid, order):
        return None
    execution = dict(order.execution or {})
    raw_filled = execution.get("filledQuantity")
    status = str(order.status).upper()
    order_time = str(order.ordered_at)
    if status == "FILLED":
        if raw_filled == Decimal(claim.quantity):
            price = execution.get("averageFilledPrice")
            if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                return None
            if price != price.to_integral_value():
                return TossReadback(
                    "partial_fill",
                    order_time,
                    execution=execution,
                    filled_qty=claim.quantity,
                )
            fill_price = int(price)
            if execution.get("filledAmount") not in (None, price * claim.quantity):
                return TossReadback(
                    "partial_fill",
                    order_time,
                    execution=execution,
                    filled_qty=claim.quantity,
                )
            if (claim.side == "buy" and fill_price > claim.price) or (
                claim.side == "sell" and fill_price < claim.price
            ):
                return None
            return TossReadback("filled", order_time, fill_price, execution)
        partial = _positive_whole_fill(raw_filled, claim.quantity)
        if partial is not None:
            return TossReadback(
                "partial_fill", order_time, execution=execution, filled_qty=partial
            )
        return None
    if raw_filled is None:
        if status in {"PENDING", "PENDING_CANCEL"}:
            return TossReadback("open", order_time)
        return None
    filled = raw_filled
    if not isinstance(filled, Decimal) or not filled.is_finite():
        return None
    if filled == Decimal(0):
        if status == "CANCELED":
            return TossReadback("cancelled", order_time)
        if status == "REJECTED":
            return TossReadback("rejected", order_time)
        if status in {"PENDING", "PENDING_CANCEL"}:
            return TossReadback("open", order_time)
        if status == "REPLACED":
            # The Toss contract does not say whether a cancelled original turns
            # REPLACED, nor that its replacement carries terminal evidence.
            return TossReadback("replaced", order_time)
        return None
    if status == "CANCELED":
        partial = _positive_whole_fill(filled, claim.quantity)
        if partial is not None:
            return TossReadback(
                "partial_fill", order_time, execution=execution, filled_qty=partial
            )
    return None


def fill_venue(filled_at: Any, claim: OrderClaim, closes: datetime) -> str:
    """NXT only when the fill landed inside the NXT-only premarket."""
    try:
        moment = datetime.fromisoformat(str(filled_at))
    except ValueError:
        return "integrated_unverified"
    if moment.utcoffset() is None:
        return "integrated_unverified"
    if claim.sent_from.replace(microsecond=0) <= moment < closes:
        return "NXT"
    return "integrated_unverified"


async def recover_toss_leg(
    journal: PilotJournal,
    events: list[PilotEvent],
    clock: Callable[[], datetime],
    *,
    confirm: bool,
    account_ref: str,
) -> str:
    first = events[0]
    signal_id = first.signal_id
    data = first.payload
    if data.get("account_ref") != account_ref:
        return "account_binding_mismatch"
    cid = data["client_order_id"]
    claim = OrderClaim(
        signal_id=signal_id,
        symbol=data["symbol"],
        side=data["side"],
        price=data["price"],
        sent_from=first.at,
        sent_through=first.at + timedelta(seconds=10),
        quantity=payload_quantity(data),
    )
    now = clock()
    deadlines = session_deadlines(data["session"], first.at)
    ack = next((event.payload for event in events if event.kind == "ack"), None)
    if ack is None and now < claim.sent_through:
        return "open"

    async def unresolved(reason: str, **extra: Any) -> str:
        observed_at = clock()
        payload = {"reason": reason} | extra
        matching = None
        if events[-1].kind == "unresolved":
            previous = {
                key: value
                for key, value in events[-1].payload.items()
                if key != "notice_delivered"
            }
            if previous == payload:
                matching = events[-1]
        if (
            matching is not None
            and matching.payload.get("notice_delivered") is not False
        ):
            return "unresolved"
        try:
            delivered = await toss.notify_unresolved(signal_id, first.at, observed_at)
        except Exception:
            if matching is None:
                await journal.append(
                    signal_id,
                    "unresolved",
                    observed_at,
                    payload | {"notice_delivered": False},
                )
            raise
        if delivered:
            await journal.append(signal_id, "unresolved", observed_at, payload)
            return "unresolved"
        if matching is None:
            await journal.append(
                signal_id,
                "unresolved",
                observed_at,
                payload | {"notice_delivered": False},
            )
        return "unresolved_notice_unconfirmed"

    if ack is None:
        try:
            orders = await toss.day_orders(claim.symbol, first.at)
        except Exception:
            return await unresolved("complete_order_history_unavailable")
        bound = bind_lost_ack(claim, cid, orders)
        if bound is None:
            return await unresolved("no_independently_bound_broker_order")
        await journal.append(
            signal_id,
            "ack",
            clock(),
            {
                "order_no": bound,
                "client_order_id": cid,
                "source": "order_list_readback",
            },
        )
        order_id = bound
    else:
        order_id = ack["order_no"]
    try:
        order = await toss.get_order(order_id)
    except Exception:
        return await unresolved("order_detail_unavailable")
    evidence = read_toss_order(claim, cid, order_id, order)
    if evidence is None:
        return await unresolved("inconsistent_broker_order_evidence")
    if evidence.status == "replaced":
        # Fail closed: an operator reconciles; the replacement is not evidence.
        return await unresolved("original_order_replaced")
    if evidence.status == "partial_fill":
        status = await unresolved(
            "partial_fill_unresolved",
            filled_quantity=evidence.filled_qty,
            order_quantity=claim.quantity,
        )
        return "unresolved_partial_fill" if status == "unresolved" else status
    ledger_bound = None
    if evidence.status != "open":
        try:
            ledger_bound = await toss.ensure_order_ledger(
                signal_id=signal_id,
                symbol=claim.symbol,
                side=claim.side,
                price=claim.price,
                cid=cid,
                order_id=order_id,
                quantity=claim.quantity,
            )
        except Exception:
            ledger_bound = False
    if evidence.status == "filled":
        if ledger_bound is not True:
            # Without an accepted ledger row toss_reconcile cannot book the
            # fill: keep the leg open so a later pass retries the binding.
            return await unresolved("ledger_binding_failed")
        execution = evidence.execution or {}
        costs = toss.reported_costs(execution)
        await journal.append(
            signal_id,
            "filled",
            clock(),
            {
                "side": claim.side,
                "fill_price": evidence.fill_price,
                "quantity": claim.quantity,
                "fill_time": costs.pop("fill_time", "[unverified]"),
                "venue": fill_venue(execution.get("filledAt"), claim, deadlines.closes),
                "order_no": order_id,
                "order_time": evidence.order_time,
                "legacy_ledger_bound": ledger_bound,
                **costs,
            },
        )
        return "filled"
    if evidence.status in {"cancelled", "rejected"}:
        await journal.append(
            signal_id,
            evidence.status,
            clock(),
            {
                "venue": "NXT",
                "order_no": order_id,
                "terminal_source": "toss_order_detail",
                "legacy_ledger_bound": ledger_bound,
            },
        )
        return evidence.status
    if now >= deadlines.cancel_cutoff:
        return await unresolved("open_at_cancel_cutoff")
    if not confirm or now < deadlines.new_order_cutoff:
        return "open"
    if any(event.kind == "cancel_claim" for event in events):
        return "cancel_sent_pending_readback"

    cancel_claimed = False

    async def claim_cancel() -> None:
        nonlocal cancel_claimed
        send_at = clock()
        if not deadlines.opens <= send_at < deadlines.cancel_cutoff:
            raise PermissionError("P2 cancel outside its safe dispatch window")
        await journal.append(
            signal_id,
            "cancel_claim",
            send_at,
            {"venue": "NXT", "order_no": order_id},
        )
        cancel_claimed = True
        if clock() >= deadlines.cancel_cutoff:
            raise PermissionError("P2 cancel claim waited past its send deadline")

    try:
        result = await toss.cancel(
            order_id=order_id, confirm=confirm, before_send=claim_cancel
        )
    except Exception:
        return await unresolved("cancel_unconfirmed")
    replacement = result.get("replacement_order_id")
    if result.get("success") is True and isinstance(replacement, str):
        await journal.append(
            signal_id,
            "cancel_ack",
            clock(),
            {"order_no": replacement, "original_order_no": order_id},
        )
        return "cancel_sent_pending_readback"
    if not cancel_claimed:
        return "open"
    return await unresolved("cancel_unconfirmed")

"""Recover journaled P2 legs through complete KIS daily order evidence."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from app.services import kis_live_p2_adapter as broker
from app.services.kis_live_p2_evidence import (
    BrokerOrderIdentity,
    OrderClaim,
    read_confirmed_order,
    resolve_lost_ack,
    session_deadlines,
)
from app.services.kis_live_p2_journal import PilotEvent, PilotJournal, payload_quantity


async def recover_leg(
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
            delivered = await broker.notify_unresolved(signal_id, first.at, observed_at)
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

    try:
        rows: list[dict[str, Any]] = await broker.daily_orders(
            claim.symbol, first.at, account_ref
        )
    except Exception:
        return await unresolved("complete_daily_history_unavailable")
    if ack is None:
        identity = resolve_lost_ack(claim, rows, complete=True)
        if identity is None or not await broker.owns_pilot_order(
            claim=claim, identity=identity, repair_branch=True
        ):
            return await unresolved("no_independently_bound_broker_order")
        await journal.append(
            signal_id,
            "ack",
            clock(),
            {
                "order_no": identity.order_no,
                "branch_no": identity.branch_no,
                "source": "daily_order_readback",
            },
        )
    else:
        identity = BrokerOrderIdentity(ack["order_no"], ack["branch_no"])
    evidence = read_confirmed_order(claim, identity, rows)
    if evidence is None:
        return await unresolved("inconsistent_broker_order_evidence")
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
            ledger_bound = await broker.ensure_order_ledger(
                claim=claim, identity=identity, order_time=evidence.order_time
            )
        except Exception:
            ledger_bound = False
    if evidence.status == "filled":
        price = evidence.fill_price
        if price is None:
            return await unresolved("missing_fill_price")
        details = await broker.recorded_fill_details(
            symbol=claim.symbol,
            side=claim.side,
            order_no=identity.order_no,
            claimed_at=first.at,
            fill_price=price,
            quantity=claim.quantity,
        )
        await journal.append(
            signal_id,
            "filled",
            clock(),
            {
                "side": claim.side,
                "fill_price": price,
                "quantity": claim.quantity,
                "fill_time": "[unverified]",
                "venue": "NXT",
                "order_no": identity.order_no,
                "order_time": evidence.order_time,
                "legacy_ledger_bound": ledger_bound,
                **details,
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
                "order_no": identity.order_no,
                "terminal_source": "daily_order_readback",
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

    async def claim_cancel() -> None:
        send_at = clock()
        if not deadlines.opens <= send_at < deadlines.cancel_cutoff:
            raise PermissionError("P2 cancel outside its safe dispatch window")
        await journal.append(
            signal_id,
            "cancel_claim",
            send_at,
            {
                "venue": "NXT",
                "order_no": identity.order_no,
            },
        )
        if clock() >= deadlines.cancel_cutoff:
            raise PermissionError("P2 cancel claim waited past its send deadline")

    try:
        result = await broker.cancel(
            identity=identity,
            symbol=claim.symbol,
            side=claim.side,
            account_ref=account_ref,
            price=claim.price,
            quantity=claim.quantity,
            confirm=confirm,
            before_send=claim_cancel,
        )
    except Exception:
        return await unresolved("cancel_unconfirmed")
    if result.get("odno"):
        await journal.append(
            signal_id,
            "cancel_ack",
            clock(),
            {"order_no": result["odno"], "order_time": result.get("ord_tmd")},
        )
    return "cancel_sent_pending_readback"

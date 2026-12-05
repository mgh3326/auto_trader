"""Order records read out of each order journal and ledger (pure, hk 8468).

A record is one order (or one refusal, or one planned-but-never-sent leg) tied
to one level plan id by the row itself. A fill is only what a ledger or a journal
proved; a send response body or a price bar never counts. Quantities that cannot
be proven are ``None``, never zero.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.symbol import to_db_symbol
from app.core.timezone import trade_day_kst
from app.services.execution_ledger.supersede import (
    normalize_order_id,
    supersede_provisional,
)
from app.services.retro_v1.envelope import safe_code

#: Ledger ``correlation_id`` of an order the loopback intent route sent for a
#: ``kis_mock`` intent: this prefix plus the submit journal key. A test keeps it
#: equal to the forwarder's own helper.
E1_CORRELATION_PREFIX = "intent-gateway:"

_KIS_MOCK_CLAIMS_FILL = frozenset({"fill", "reconciled"})
_KIS_MOCK_TERMINAL = frozenset({"cancelled", "expired", "reconciled", "failed"})
_KIS_LIVE_TERMINAL = frozenset({"filled", "cancelled", "expired", "rejected"})
_TOSS_TERMINAL = frozenset({"filled", "cancelled", "expired", "rejected"})
_UNSENT_STATES = frozenset({"refused", "not_sent"})
#: Mock executor comparison books (price-only ranking, paired entry styles);
#: their strategy ids end in the arm name. A test keeps these equal to the
#: executor's own constants.
COMPARISON_ARMS = ("price_only", "recovery_cross", "bar_retest")


@dataclass(frozen=True)
class OrderRecord:
    source: str
    ref: str
    #: Records of one path are one order effort; paths are never added together.
    path: str
    account_class: str
    side: str
    plan_id: int
    state: str
    #: An order reached, or may have reached, a venue.
    sent: bool
    refused: bool = False
    terminal: bool = False
    #: The send outcome is unknown (never resent).
    unresolved: bool = False
    reason: str | None = None
    #: ``refused_before_send`` or ``rejected_by_venue``.
    refusal: str | None = None
    order_qty: Decimal | None = None
    #: Proven filled quantity; ``None`` when a fill is claimed but unmeasured.
    filled_qty: Decimal | None = Decimal(0)
    price: Decimal | None = None
    fill_at: datetime | None = None
    fill_time_basis: str | None = None
    #: Broker-reported fee plus tax, ``None`` unless every fill carried one.
    fee: Decimal | None = None
    sent_at: datetime | None = None
    sent_basis: str | None = None
    decided_at: datetime | None = None
    #: Instant the record belongs to, for the restated-plan time bound.
    at: datetime | None = None
    #: ``target`` or ``stop`` for a reduce intent.
    leg: str | None = None
    #: A comparison arm that must not outrank the default one.
    secondary: bool = False


@dataclass(frozen=True)
class OrderKey:
    """The identity ledger fill rows of one order must match."""

    broker: str
    account_mode: str
    symbol: str
    side: str
    currency: str
    order_no: str
    #: KST day for KIS (numbers are reused across days), ``None`` otherwise.
    day: object | None


@dataclass(frozen=True)
class Executions:
    quantity: Decimal
    price: Decimal | None
    at: datetime | None
    basis: str | None
    fee: Decimal | None


def decimal_or_none(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def parse_instant(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.utcoffset() is not None else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def symbol_key(symbol: str, broker: str) -> str:
    text = str(symbol or "").strip().upper()
    return to_db_symbol(text) if broker == "toss" else text


def order_key(
    *,
    broker: str,
    account_mode: str,
    symbol: str,
    side: str,
    currency: str,
    order_no: object,
    sent_at: datetime | None,
) -> OrderKey | None:
    number = normalize_order_id(order_no)
    if not number:
        return None
    day = None
    if broker == "kis":
        if sent_at is None:
            return None
        day = trade_day_kst(sent_at)
    return OrderKey(
        broker, account_mode, symbol_key(symbol, broker), side, currency, number, day
    )


def row_key(row: Any) -> OrderKey | None:
    return order_key(
        broker=row.broker,
        account_mode=row.account_mode,
        symbol=row.symbol,
        side=row.side,
        currency=str(row.currency).upper(),
        order_no=row.broker_order_id,
        sent_at=row.filled_at,
    )


def execution_evidence(rows: Sequence[Any]) -> Executions | None:
    """What the in-effect ledger rows of one order prove.

    KIS rows: a reconciler row is the broker's cumulative figure, and two
    websocket producers can write one execution twice, so the quantity is the
    largest authoritative row or the largest single websocket notice, never a
    sum (a lower bound, hk 8004). Other brokers sum after the ROB-1379
    supersede rule. A broker fill time is preferred over an order time.
    """
    if not rows:
        return None
    kept, _ = supersede_provisional(rows)
    if rows[0].broker == "kis":
        authoritative = [row for row in kept if row.source != "websocket"]
        pool = authoritative or kept
        chosen = [max(pool, key=lambda row: row.filled_qty)]
    else:
        chosen = kept
    quantity = sum((Decimal(row.filled_qty) for row in chosen), Decimal(0))
    if quantity <= 0:
        return None
    price = (
        sum(Decimal(row.filled_qty) * Decimal(row.filled_price) for row in chosen)
        / quantity
    )
    fee = _recorded_fee(chosen)
    timed = [row for row in rows if row.filled_at_basis == "broker_fill_time"] or [
        row for row in rows if row.filled_at_basis in (None, "observed_at")
    ]
    timed = timed or list(rows)
    first = min(timed, key=lambda row: row.filled_at)
    return Executions(
        quantity,
        price,
        first.filled_at,
        first.filled_at_basis or "observed_at",
        fee,
    )


def _first_fill(
    execs: Executions | None, observed: datetime | None
) -> tuple[datetime | None, str | None]:
    """The earliest fill instant two views of one order support.

    A broker fill time wins; otherwise the earliest observation. An order time is
    returned only when nothing observed the fill, and it keeps its own basis.
    """
    if execs is not None and execs.basis == "broker_fill_time":
        return execs.at, execs.basis
    seen = [] if observed is None else [observed]
    if execs is not None and execs.basis == "observed_at" and execs.at is not None:
        seen.append(execs.at)
    if seen:
        return min(seen), "observed_at"
    if execs is not None and execs.at is not None:
        return execs.at, execs.basis
    return None, None


def _recorded_fee(rows: Sequence[Any]) -> Decimal | None:
    total = Decimal(0)
    for row in rows:
        if row.fee_basis != "broker_reported" or row.fee_amount is None:
            return None
        if str(row.fee_currency or "").upper() != str(row.currency or "").upper():
            return None
        total += Decimal(row.fee_amount)
        if row.tax_amount is not None:
            total += Decimal(row.tax_amount)
    return total


# --------------------------------------------------------------------------
# level-plan mock executor journal
# --------------------------------------------------------------------------
def mock_record(row: Mapping[str, Any], execs: Executions | None) -> OrderRecord | None:
    """One ``mock_strategy_orders`` entry leg of the level-plan mock executor."""
    meta = row["meta"] or {}
    plan_id = _int(meta.get("plan_id"))
    if plan_id is None:
        return None
    arm = meta.get("arm")
    venue = row["venue"]
    status = row["status"]
    journal = decimal_or_none(meta.get("filled_qty"))
    filled = Decimal(0) if journal is None else journal
    order_qty = decimal_or_none(row["qty"])
    recorded_at = parse_instant(meta.get("recorded_at"))
    # The in-effect ledger of this exact order may prove more than the journal's
    # last pass. The two are views of one order, so the larger one is used.
    ledger_ahead = execs is not None and execs.quantity > filled
    common = {
        "source": "mock_strategy_orders",
        "ref": f"mock_strategy_orders:{row['id']}",
        "path": f"level_plan_mock:{venue}:{arm or 'default'}",
        "account_class": "mock",
        "side": row["side"],
        "plan_id": plan_id,
        "state": status,
        "order_qty": order_qty,
        "at": recorded_at,
        "secondary": str(row["strategy_id"]).rsplit(".", 1)[-1] in COMPARISON_ARMS,
    }
    if status == "planned":
        return OrderRecord(**common, sent=False)
    if status == "rejected" and filled <= 0 and not ledger_ahead:
        broker_status = meta.get("broker_status")
        before = broker_status in ("pre_dispatch_refused", "broker_confirmed_absent")
        return OrderRecord(
            **common,
            sent=False,
            refused=True,
            terminal=True,
            refusal="refused_before_send" if before else "rejected_by_venue",
            reason=safe_code(broker_status),
        )
    if status in ("filled", "closed") and journal is None:
        filled = None
    # ``opened_at`` is set by the first positive observation and never moved;
    # ``meta.fill_observed_at`` moves on every later fill, so it is not used.
    observed = parse_instant(row["opened_at"])
    price = fee = fill_at = basis = None
    if ledger_ahead:
        # More than the order asked for means the two do not describe one order.
        if order_qty is not None and execs.quantity > order_qty:
            filled = None
        else:
            filled, price, fee = execs.quantity, execs.price, execs.fee
            fill_at, basis = _first_fill(execs, observed)
    elif filled is not None and filled > 0:
        price = decimal_or_none(row["entry_price"])
        fee = decimal_or_none(meta.get("fee_amount"))
        if meta.get("fee_currency") not in (None, "USD"):
            fee = None
        if execs is not None and execs.basis == "broker_fill_time":
            fill_at, basis = execs.at, execs.basis
        elif observed is not None:
            fill_at, basis = observed, "observed_at"
    complete = filled is not None and order_qty is not None and filled >= order_qty
    # The send claim stores its own time on comparison entries; other legs only
    # keep when the journal row was recorded, just before the claim.
    claimed_at = parse_instant(meta.get("entry_claimed_at"))
    return OrderRecord(
        **common,
        sent=True,
        terminal=complete
        or status in ("filled", "closed", "canceled", "rejected")
        or bool(meta.get("terminal")),
        # A proven fill shows the order reached the venue.
        unresolved=status in ("sending", "uncertain") and not ledger_ahead,
        reason=safe_code(meta.get("broker_status"), fallback=None),
        filled_qty=filled,
        price=price,
        fill_at=fill_at,
        fill_time_basis=basis,
        fee=fee,
        sent_at=claimed_at or recorded_at,
        sent_basis="mock_send_claimed" if claimed_at else "mock_journal_recorded",
    )


# --------------------------------------------------------------------------
# intent journal children and their broker ledgers
# --------------------------------------------------------------------------
_E1_PATHS = {"kis_mock": "mock", "kis_live": "live", "toss_live": "live"}


def e1_record(
    child: Mapping[str, Any],
    ledger: Mapping[str, Any] | None,
    execs: Executions | None,
) -> OrderRecord | None:
    """One submit child of a level-plan intent, with its ledger evidence."""
    account = child["account"]
    account_class = _E1_PATHS.get(account)
    plan_id = _int(child["level_plan_id"])
    if account_class is None or plan_id is None:
        return None
    side = child["side"]
    if child["child_id"] is None:
        return OrderRecord(
            source="execution_child_request",
            ref=f"execution_intents:{child['intent_id']}",
            path=f"e1:{account}",
            account_class=account_class,
            side=side,
            plan_id=plan_id,
            state="intent_issued",
            sent=False,
            decided_at=child["issued_at"],
            at=child["issued_at"],
            leg=child.get("level_plan_leg"),
        )
    if child["action"] != "submit":
        return None
    state = child["state"]
    common = {
        "source": "execution_child_request",
        "ref": f"execution_child_requests:{child['child_id']}",
        "path": f"e1:{account}",
        "account_class": account_class,
        "side": side,
        "plan_id": plan_id,
        "state": state,
        "order_qty": decimal_or_none(child["quantity"]),
        "decided_at": child["issued_at"],
        "at": child["requested_at"],
        "leg": child.get("level_plan_leg"),
    }
    if state in _UNSENT_STATES:
        # ``broker_rejected`` is the venue's refusal, proven to create no order.
        venue = state == "not_sent" and child["refusal_reason"] == "broker_rejected"
        return OrderRecord(
            **common,
            sent=False,
            refused=True,
            terminal=True,
            refusal="rejected_by_venue" if venue else "refused_before_send",
            reason=safe_code(child["refusal_reason"]),
        )
    if state == "shadowed":
        return OrderRecord(**common, sent=False)
    unresolved = state in ("sending", "uncertain")
    sent = {
        "sent": True,
        "unresolved": unresolved,
        "sent_at": child["requested_at"],
        "sent_basis": "child_journal",
    }
    return _with_ledger(account, OrderRecord(**common, **sent), ledger, execs)


def _with_ledger(
    account: str,
    record: OrderRecord,
    ledger: Mapping[str, Any] | None,
    execs: Executions | None,
) -> OrderRecord:
    exec_qty = Decimal(0) if execs is None else execs.quantity
    booked = None if ledger is None else decimal_or_none(ledger.get("filled_qty"))
    status = None if ledger is None else str(ledger.get("status") or "")
    price = None if execs is None else execs.price
    fee = None
    claimed = False
    terminal = False
    rejected = False
    quantity = exec_qty
    if account == "kis_mock":
        lifecycle = None if ledger is None else ledger.get("lifecycle_state")
        claimed = lifecycle in _KIS_MOCK_CLAIMS_FILL
        detail = None if ledger is None else ledger.get("last_reconcile_detail")
        confirmed = isinstance(detail, Mapping) and bool(
            detail.get("broker_cancel_confirmed")
        )
        terminal = lifecycle in _KIS_MOCK_TERMINAL and (
            lifecycle != "cancelled" or confirmed
        )
        rejected = status == "rejected"
    else:
        quantity = max(booked or Decimal(0), exec_qty)
        claimed = status == "filled"
        if ledger is not None and booked is not None and booked >= exec_qty:
            price = decimal_or_none(ledger.get("avg_fill_price")) or price
        terminal_states = (
            _KIS_LIVE_TERMINAL if account == "kis_live" else _TOSS_TERMINAL
        )
        terminal = status in terminal_states and not (
            ledger is not None and ledger.get("requires_manual_review")
        )
        rejected = status == "rejected"
    if execs is not None and execs.quantity >= quantity:
        fee = execs.fee
    if rejected and quantity <= 0:
        return replace(
            record,
            sent=False,
            refused=True,
            terminal=True,
            refusal="rejected_by_venue",
            reason=safe_code(None if ledger is None else ledger.get("response_code")),
        )
    filled: Decimal | None = quantity
    if quantity <= 0 and claimed:
        filled = None
    fill_at = basis = None
    if quantity > 0:
        if execs is not None and execs.at is not None:
            fill_at, basis = execs.at, execs.basis
        elif ledger is not None and ledger.get("reconciled_at") is not None:
            fill_at, basis = ledger["reconciled_at"], "observed_at"
    if record.order_qty is not None and quantity >= record.order_qty:
        terminal = True
    return replace(
        record,
        terminal=terminal,
        filled_qty=filled,
        price=price if quantity > 0 else None,
        fill_at=fill_at,
        fill_time_basis=basis,
        fee=fee if quantity > 0 else None,
    )


# --------------------------------------------------------------------------
# live pilot journals
# --------------------------------------------------------------------------
def upbit_pilot_records(
    rows: Iterable[tuple[int, Mapping[str, Any]]],
) -> list[OrderRecord]:
    """P1 buy claims that name a level plan (``(row id, event)`` pairs)."""
    legs: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for ident, event in rows:
        legs.setdefault(str(event.get("key")), []).append((ident, event))
    records = []
    for events in legs.values():
        claim = next((item for item in events if item[1].get("kind") == "claim"), None)
        if claim is None:
            continue
        ident, body = claim
        plan_id = _int(body.get("level_plan_id"))
        if plan_id is None or body.get("side") != "buy":
            continue
        by_kind = {event.get("kind"): (i, event) for i, event in events}
        order_qty = decimal_or_none(body.get("quantity"))
        common = {
            "source": "upbit_pilot_event",
            "path": "pilot:upbit_p1",
            "account_class": "live",
            "side": "buy",
            "plan_id": plan_id,
            "order_qty": order_qty,
            "at": parse_instant(body.get("at")),
        }
        sent_entry = by_kind.get("send_entered")
        terminal = by_kind.get("terminal")
        sent_at = None if sent_entry is None else parse_instant(sent_entry[1].get("at"))
        if terminal is None:
            accepted = by_kind.get("submitted")
            if accepted is not None:
                records.append(
                    OrderRecord(
                        **common,
                        ref=f"upbit_execution_pilot_events:{accepted[0]}",
                        state="submitted",
                        sent=True,
                        sent_at=sent_at,
                        sent_basis="pilot_send_entered" if sent_at else None,
                    )
                )
            elif sent_entry is None:
                records.append(
                    OrderRecord(
                        **common,
                        ref=f"upbit_execution_pilot_events:{ident}",
                        state="claim",
                        sent=False,
                    )
                )
            else:
                records.append(
                    OrderRecord(
                        **common,
                        ref=f"upbit_execution_pilot_events:{sent_entry[0]}",
                        state="send_entered",
                        sent=True,
                        unresolved=True,
                        sent_at=sent_at,
                        sent_basis="pilot_send_entered",
                    )
                )
            continue
        tid, end = terminal
        state = str(end.get("state"))
        ref = f"upbit_execution_pilot_events:{tid}"
        if state in ("not_sent", "not_sent_after_marker", "rejected"):
            records.append(
                OrderRecord(
                    **common,
                    ref=ref,
                    state=state,
                    sent=False,
                    refused=True,
                    terminal=True,
                    refusal="rejected_by_venue"
                    if state == "rejected"
                    else "refused_before_send",
                    reason=safe_code(end.get("reason") or state),
                )
            )
            continue
        quantity = decimal_or_none(end.get("quantity"))
        trades = end.get("trades") or []
        funds = decimal_or_none(end.get("funds"))
        times = [parse_instant(trade.get("created_at")) for trade in trades]
        times = [at for at in times if at is not None]
        has_fill = quantity is not None and quantity > 0
        records.append(
            OrderRecord(
                **common,
                ref=ref,
                state=state,
                sent=True,
                terminal=True,
                filled_qty=quantity,
                price=funds / quantity if has_fill and funds else None,
                fill_at=min(times) if has_fill and times else None,
                fill_time_basis="broker_fill_time" if has_fill and times else None,
                fee=decimal_or_none(end.get("fee")) if has_fill else None,
                sent_at=sent_at,
                sent_basis="pilot_send_entered" if sent_at else None,
            )
        )
    return records


def nxt_pilot_records(
    rows: Iterable[tuple[int, str, str, datetime, Mapping[str, Any]]],
) -> list[OrderRecord]:
    """P2 buy claims that name a level plan: ``(seq, signal, kind, at, payload)``."""
    signals: dict[str, list[tuple[int, str, datetime, Mapping[str, Any]]]] = {}
    for seq, signal, kind, at, payload in rows:
        signals.setdefault(signal, []).append((seq, kind, at, payload))
    records = []
    for events in signals.values():
        claim = next((item for item in events if item[1] == "claim"), None)
        if claim is None:
            continue
        cseq, _, claimed_at, body = claim
        plan_id = _int(body.get("level_plan_id"))
        if plan_id is None or body.get("side") != "buy":
            continue
        order_qty = decimal_or_none(body.get("quantity", 1))
        last = {kind: (seq, at, payload) for seq, kind, at, payload in events}
        common = {
            "source": "kis_nxt_pilot_event",
            "path": "pilot:kis_nxt_p2",
            "account_class": "live",
            "side": "buy",
            "plan_id": plan_id,
            "order_qty": order_qty,
            "at": claimed_at,
            "sent_at": claimed_at,
            "sent_basis": "pilot_claim",
        }
        if "filled" in last:
            seq, at, payload = last["filled"]
            quantity = decimal_or_none(payload.get("quantity", 1))
            broker_at = parse_instant(payload.get("fill_time"))
            costs = last.get("cost_update", last["filled"])[2]
            fee = decimal_or_none(costs.get("broker_fee"))
            tax = decimal_or_none(costs.get("broker_tax"))
            records.append(
                OrderRecord(
                    **common,
                    ref=f"kis_live_p2_nxt_events:{seq}",
                    state="filled",
                    sent=True,
                    terminal=True,
                    filled_qty=quantity,
                    price=decimal_or_none(payload.get("fill_price")),
                    fill_at=broker_at or at,
                    fill_time_basis="broker_fill_time" if broker_at else "observed_at",
                    fee=None if fee is None or tax is None else fee + tax,
                )
            )
        elif "rejected" in last:
            seq, _, payload = last["rejected"]
            records.append(
                OrderRecord(
                    **{
                        key: value
                        for key, value in common.items()
                        if key not in ("sent_at", "sent_basis")
                    },
                    ref=f"kis_live_p2_nxt_events:{seq}",
                    state="rejected",
                    sent=False,
                    refused=True,
                    terminal=True,
                    refusal="rejected_by_venue",
                    reason=safe_code(payload.get("reason") or "rejected"),
                )
            )
        elif "cancelled" in last:
            records.append(
                OrderRecord(
                    **common,
                    ref=f"kis_live_p2_nxt_events:{last['cancelled'][0]}",
                    state="cancelled",
                    sent=True,
                    terminal=True,
                )
            )
        else:
            records.append(
                OrderRecord(
                    **common,
                    ref=f"kis_live_p2_nxt_events:{cseq}",
                    state="ack" if "ack" in last else "claim",
                    sent=True,
                    unresolved="ack" not in last,
                )
            )
    return records


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None

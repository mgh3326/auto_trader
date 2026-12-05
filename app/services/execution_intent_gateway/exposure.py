"""hk 6066 (6033 K2) — a read-only ``exposure`` block for ``GET /intents/<id>``.

Pure functions. They only *report* what the cap rules already count; they never
decide anything and never feed back into :func:`decisions.decide` or
:func:`upbit_decisions.decide_upbit_child`.

* The per-order high-water figures are :func:`decisions._exposure_by_order`
  (kis_mock) and the per-submit figures :func:`upbit_decisions.sent_exposure`
  counts (upbit_live), so this block can never disagree with the cap check.
* **D-4 holds: a confirmed cancel releases nothing.** ``release`` is always
  ``"none"``. ``cancel_evidence`` is an observation (broker terminal state plus a
  ledger that shows no fill), the raw material of a later, separately decided,
  release (K9). Nothing here frees a cap.
* Unknown stays unknown. Evidence that is missing, ambiguous or conflicting
  yields ``confirmed_cancel_no_fill: false`` with the reason left visible, never
  a guess.
* ``broker_final_filled_qty`` (hk 8004) is the quantity the broker finally
  filled for one order, served only from broker evidence and only once the order
  is proven finished. It must never be a guess, so an unknown is
  ``null`` with ``broker_final_filled_qty_reason``, **never 0**: a ``"0"`` is
  served only when the broker itself ended the order with nothing traded, which
  today means an Upbit order read in a final state with executed volume 0. A
  kis_mock order has no order-level broker total in the database, so a number is
  served only for a single order the broker's fill notices fill in full.
* ``ledger_filled_qty_lower_bound`` (hk 8004, design decision r869191semr) is what
  Fillwire may size a dependent sell from while the final quantity is unknown. It is
  what the execution ledger *proves* was filled for the order's own lineage,
  **explicitly a lower bound** (``..._basis``): a fill not ingested yet is simply
  absent, so the broker may have filled more but never less, and a sell sized from it
  can under-sell, never over-sell. It is a separate field so that
  ``broker_final_filled_qty`` stays ``null`` unless the broker's total is proven.
  kis_mock: per order, the broker's cumulative row once the ledger has one, else the
  largest *single* fill notice, never the sum of notices (two producers can write one
  fill twice before a reconcile). upbit_live: the ledger fills of the order's uuid,
  capped by the broker's executed volume wherever the broker has read the order. It
  is ``null`` with ``..._reason`` only when the fills cannot be attributed to the
  order with certainty (an ambiguous ledger row or order identity, an unseen
  replacement, more fills than the order, no order, a shadow, no evidence read);
  ``"0"`` is a real lower bound.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final

from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    _exposure_by_order,
)
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    LedgerOrder,
    _fills_conflict,
    _lineages,
    _single,
    lineage_orders,
)
from app.services.execution_intent_gateway.upbit_decisions import (
    child_notional,
    sent_exposure,
)
from app.services.execution_intent_gateway.upbit_query import exact
from app.services.kis_mock_runner.envelope import LOCKED_ENVELOPE
from app.services.strategy_sleeves.intent_orders import IntentChildOrder

#: A confirmed cancel frees no cap (D-4). Not a flag: there is nothing to turn on.
RELEASE: Final = "none"
BASIS: Final = "journal_high_water"
ZERO: Final = Decimal("0")
#: What ``ledger_filled_qty_lower_bound`` counts. Not a broker order total.
LOWER_BOUND_BASIS: Final = "execution_ledger_fill_notices"


def _evidence(
    *,
    broker_terminal: str | None,
    ledger_fill_qty: str | None,
    confirmed: bool,
    reason: str | None,
    final: tuple[str | None, str | None] = (None, "broker_terminal_unproven"),
) -> dict[str, Any]:
    """One order's ``cancel_evidence``. ``final`` is ``(quantity, reason)``: the
    quantity is ``None`` unless it is proven, and then the reason says why not.
    """
    quantity, final_reason = final
    if (quantity is None) == (final_reason is None):
        raise ValueError("a final quantity has a value or a reason, never both/neither")
    return {
        "broker_terminal": broker_terminal,
        "ledger_fill_qty": ledger_fill_qty,
        "confirmed_cancel_no_fill": confirmed,
        "reason": reason,
        "broker_final_filled_qty": quantity,
        "broker_final_filled_qty_reason": final_reason,
    }


def _unknown(reason: str) -> tuple[str | None, str | None]:
    return None, reason


def _lower_bound_keys(bound: tuple[str | None, str | None]) -> dict[str, Any]:
    """The three ``ledger_filled_qty_lower_bound*`` keys of one order.

    ``bound`` is ``(quantity, reason)``: a quantity (the basis names what it counts)
    or a reason, never both and never neither.
    """
    quantity, reason = bound
    if (quantity is None) == (reason is None):
        raise ValueError("a lower bound has a value or a reason, never both/neither")
    return {
        "ledger_filled_qty_lower_bound": quantity,
        "ledger_filled_qty_lower_bound_basis": (
            LOWER_BOUND_BASIS if quantity is not None else None
        ),
        "ledger_filled_qty_lower_bound_reason": reason,
    }


def _kis_final_filled(
    rows: Sequence[ChildSnapshot],
    ledger_order: LedgerOrder | None,
    evidence: LedgerEvidence,
    *,
    ledger_rows: int,
    key_is_shared: bool,
) -> tuple[str | None, str | None]:
    """The quantity the broker finally filled for one kis_mock order lineage.

    The DB-only reader has two kinds of fill evidence and neither is an
    order-level broker total. The in-effect execution-ledger rows are the
    broker's own fill notices, so they are a *lower bound* whatever the order
    state is: a notice not ingested yet is simply absent, and an absence is not
    "nothing traded". The ledger row's ``filled_qty`` is the holdings
    reconciler's estimate and is ``0`` by default for a row that never recorded
    one, so it proves nothing and can only conflict.

    A number is therefore served in one case only: the lineage placed a single
    order and the broker's fill notices account for all of it. A fill cannot
    exceed the order, so a total at the order's quantity is final. A confirmed
    cancel, an expiry or a partial fill leave the total open (the notices seen
    may be all of them or not), so they answer ``null`` and the observed lower
    bound stays in ``ledger_fill_qty``.
    """
    if ledger_rows > 1:
        return _unknown("ledger_row_ambiguous")
    orders = lineage_orders(rows, ledger_order)
    if not orders.identity_known or key_is_shared:
        return _unknown("order_identity_ambiguous")
    if ledger_order is None:
        return _unknown("no_ledger_evidence")
    if orders.replacement_unseen:
        return _unknown("replacement_unseen")
    if _fills_conflict(orders, ledger_order, evidence.filled_by_order_day):
        return _unknown("fill_evidence_conflict")
    floor = evidence.fill_floor_by_order_day
    if floor is None:
        return _unknown("no_ledger_evidence")
    current = orders.current
    # "Filled in full" is a claim about the broker's total, so it rests on what the
    # ledger proves (``floor``), not on the sum of notices: half an order recorded
    # twice adds up to all of it and would be served as final.
    proven = sum(floor.get(o.key, 0) for o in orders.placed)
    filled_in_full = (
        current is not None
        and current.quantity > 0
        and floor.get(current.key, 0) >= current.quantity
    )
    if filled_in_full and len(orders.placed) == 1:
        return str(proven), None
    if filled_in_full:
        # An amend placed a replacement: the order before it may have filled in
        # part, and its notices are as open as any other.
        return _unknown("replacement_fills_unproven")
    if ledger_order.lifecycle_state == "expired":
        return _unknown("expiry_not_broker_evidence")
    if (
        ledger_order.lifecycle_state == "cancelled"
        and ledger_order.broker_cancel_confirmed is True
    ):
        return _unknown("cancel_fill_total_unrecorded")
    return _unknown("broker_terminal_unproven")


def _kis_ledger_lower_bound(
    rows: Sequence[ChildSnapshot],
    ledger_order: LedgerOrder | None,
    evidence: LedgerEvidence,
    *,
    ledger_rows: int,
    key_is_shared: bool,
) -> tuple[str | None, str | None]:
    """The fills the ledger proves for this lineage, as a lower bound.

    Per placed order this is :func:`query.fill_floor_by_order_day`: the broker's own
    cumulative row once the ledger has one, otherwise the largest single fill notice.
    Notices are *not* added up: fillwire and the in-app monitor derive their own
    ``fill_seq`` for one execution (ROB-1379), so one fill can be two rows until a
    reconcile books the order, and a sum would then be too high. A figure a sell is
    sized from must never be too high. A notice that is not ingested yet only makes
    the bound smaller, so it is valid whatever the order's state, and ``"0"`` is a
    real lower bound. It is refused when the fills cannot be tied to this lineage: an
    ambiguous ledger row or order identity, a replacement the journal cannot name, or
    a proven fill larger than its order (a reused number's fills); and when the
    evidence carries no floor at all, which is an unknown, never a zero.
    """
    if ledger_rows > 1:
        return _unknown("ledger_row_ambiguous")
    orders = lineage_orders(rows, ledger_order)
    if not orders.identity_known or key_is_shared:
        return _unknown("order_identity_ambiguous")
    if orders.replacement_unseen:
        return _unknown("replacement_unseen")
    floor = evidence.fill_floor_by_order_day
    if floor is None:
        return _unknown("no_ledger_evidence")
    if any(floor.get(order.key, 0) > order.quantity for order in orders.placed):
        return _unknown("fill_evidence_conflict")
    return str(sum(floor.get(o.key, 0) for o in orders.placed)), None


def _kis_cancel_evidence(
    rows: Sequence[ChildSnapshot],
    ledger_rows: Sequence[LedgerOrder],
    evidence: LedgerEvidence,
    *,
    key_is_shared: bool,
) -> dict[str, Any]:
    result = _kis_cancel_core(rows, ledger_rows, evidence, key_is_shared=key_is_shared)
    result.update(
        _lower_bound_keys(
            _kis_ledger_lower_bound(
                rows,
                _single(ledger_rows),
                evidence,
                ledger_rows=len(ledger_rows),
                key_is_shared=key_is_shared,
            )
        )
    )
    return result


def _kis_cancel_core(
    rows: Sequence[ChildSnapshot],
    ledger_rows: Sequence[LedgerOrder],
    evidence: LedgerEvidence,
    *,
    key_is_shared: bool,
) -> dict[str, Any]:
    ledger_order = _single(ledger_rows)
    final = _kis_final_filled(
        rows,
        ledger_order,
        evidence,
        ledger_rows=len(ledger_rows),
        key_is_shared=key_is_shared,
    )
    if len(ledger_rows) > 1:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="ledger_row_ambiguous",
            final=final,
        )
    orders = lineage_orders(rows, ledger_order)
    if not orders.identity_known or key_is_shared:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="order_identity_ambiguous",
            final=final,
        )
    if ledger_order is None:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="no_ledger_evidence",
            final=final,
        )
    executed = sum(evidence.filled_by_order_day.get(o.key, 0) for o in orders.placed)
    terminal: str | None = None
    # The broker's terminal word, as the ledger proves it. A soft cancel (no broker
    # confirmation) is not terminal: the order may still be live.
    if ledger_order.lifecycle_state == "cancelled":
        terminal = "cancelled" if ledger_order.broker_cancel_confirmed else None
    elif ledger_order.lifecycle_state == "expired":
        terminal = "expired"
    if terminal is None:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=str(executed),
            confirmed=False,
            reason="broker_terminal_unproven",
            final=final,
        )
    if orders.replacement_unseen:
        # An amend with an unknown outcome may have placed an order the ledger
        # does not speak for.
        return _evidence(
            broker_terminal=terminal,
            ledger_fill_qty=str(executed),
            confirmed=False,
            reason="replacement_unseen",
            final=final,
        )
    if ledger_order.filled_qty is None or ledger_order.filled_qty > executed:
        return _evidence(
            broker_terminal=terminal,
            ledger_fill_qty=str(executed),
            confirmed=False,
            reason="fill_evidence_conflict",
            final=final,
        )
    if executed > 0:
        return _evidence(
            broker_terminal=terminal,
            ledger_fill_qty=str(executed),
            confirmed=False,
            reason="filled",
            final=final,
        )
    return _evidence(
        broker_terminal=terminal,
        ledger_fill_qty="0",
        confirmed=terminal == "cancelled",
        reason=None if terminal == "cancelled" else "expired_not_cancel",
        final=final,
    )


def build_kis_exposure(
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    evidence: LedgerEvidence,
) -> dict[str, Any]:
    """The exposure of a ``kis_mock`` intent. Quantities are whole shares."""
    by_root = _exposure_by_order(children)
    lineages = _lineages(children)
    orders_of = {
        root: lineage_orders(rows, _single(evidence.orders_by_root.get(root, ())))
        for root, rows in lineages.items()
    }
    holders: dict[Any, int] = {}
    for orders in orders_of.values():
        for placed in orders.placed:
            holders[placed.key] = holders.get(placed.key, 0) + 1

    listed: list[dict[str, Any]] = []
    for root, (quantity, notional) in by_root.items():
        orders = orders_of.get(root)
        shared = orders is not None and any(
            holders[placed.key] > 1 for placed in orders.placed
        )
        listed.append(
            {
                "root_idempotency_key": root,
                "high_water_quantity": quantity,
                "high_water_notional_krw": notional,
                "cancel_evidence": _kis_cancel_evidence(
                    lineages.get(root, ()),
                    evidence.orders_by_root.get(root, ()),
                    evidence,
                    key_is_shared=shared,
                ),
            }
        )
    total_quantity = sum(value[0] for value in by_root.values())
    total_notional = sum(value[1] for value in by_root.values())
    return {
        "basis": BASIS,
        "release": RELEASE,
        "cap": {
            "max_quantity": intent.max_quantity,
            "max_notional_krw": intent.max_notional_krw,
            "max_single_notional_krw": int(LOCKED_ENVELOPE.max_single_notional_krw),
        },
        "counted": {"quantity": total_quantity, "notional_krw": total_notional},
        "remaining": {
            "quantity": max(0, intent.max_quantity - total_quantity),
            "notional_krw": max(0, intent.max_notional_krw - total_notional),
        },
        "orders": listed,
    }


def _upbit_final_filled(
    order: IntentChildOrder | None, ledger_filled: Decimal
) -> tuple[str | None, str | None]:
    """The executed volume of an Upbit order the broker itself read in a final state.

    The order read (``found``) is broker evidence: its state is ``done`` or
    ``cancel`` and its executed volume is the broker's own figure, so ``"0"`` is
    a real answer there. A ledger that shows more than the broker conflicts and
    proves nothing; one that shows less is just late.
    """
    if order is None:
        return _unknown("no_order_evidence")
    if order.is_shadow:
        return _unknown("shadow_order")
    if order.evidence is None or order.order_uuid is None:
        return _unknown("no_order_evidence")
    if not order.resolved:
        return _unknown("broker_terminal_unproven")
    if ledger_filled > order.evidence.executed_volume:
        return _unknown("fill_evidence_conflict")
    return exact(order.evidence.executed_volume), None


def _upbit_ledger_lower_bound(
    order: IntentChildOrder | None, ledger_filled: Decimal
) -> tuple[str | None, str | None]:
    """The in-effect execution-ledger fills of this order's own uuid, as a lower bound.

    The ledger rows are matched to the order by its broker uuid, so they are its own
    fills (already de-duplicated against a reconcile row by ROB-1379). Two websocket
    producers could still write one trade twice before a reconcile, so wherever the
    broker has read the order its own executed volume caps the figure: the broker's
    volume at the read can only be lower than what it has filled since, never higher.
    A final read that shows *less* than the ledger is a conflict and proves nothing.
    With no read of the order the figure is the ledger's alone.
    """
    if order is None:
        return _unknown("no_order_evidence")
    # A shadow child never carries a broker uuid or an evidence row, so it is named
    # before the uuid is asked for (as ``_upbit_final_filled`` does).
    if order.is_shadow:
        return _unknown("shadow_order")
    if order.order_uuid is None:
        return _unknown("no_order_evidence")
    if order.evidence is None:
        return exact(ledger_filled), None
    broker = order.evidence.executed_volume
    if order.resolved and ledger_filled > broker:
        return _unknown("fill_evidence_conflict")
    return exact(min(ledger_filled, broker)), None


def _upbit_cancel_evidence(
    order: IntentChildOrder | None, ledger_filled: Decimal
) -> dict[str, Any]:
    result = _upbit_cancel_core(order, ledger_filled)
    result.update(_lower_bound_keys(_upbit_ledger_lower_bound(order, ledger_filled)))
    return result


def _upbit_cancel_core(
    order: IntentChildOrder | None, ledger_filled: Decimal
) -> dict[str, Any]:
    final = _upbit_final_filled(order, ledger_filled)
    if order is None:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="no_order_evidence",
            final=final,
        )
    if order.is_shadow:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="shadow_order",
            final=final,
        )
    found = order.evidence
    if found is None or order.order_uuid is None:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=None,
            confirmed=False,
            reason="no_order_evidence",
            final=final,
        )
    terminal = found.broker_state if order.resolved else None
    if terminal is None:
        return _evidence(
            broker_terminal=None,
            ledger_fill_qty=exact(ledger_filled),
            confirmed=False,
            reason="broker_terminal_unproven",
            final=final,
        )
    # The order is closed at the broker. It counts as a cancel with no fill only
    # when neither the broker's executed volume nor the ledger saw a trade.
    no_fill = found.executed_volume == ZERO and ledger_filled == ZERO
    confirmed = terminal == "cancel" and no_fill
    reason: str | None = None
    if not confirmed:
        reason = "filled" if not no_fill else "ended_not_cancel"
    return _evidence(
        broker_terminal=terminal,
        ledger_fill_qty=exact(ledger_filled),
        confirmed=confirmed,
        reason=reason,
        final=final,
    )


def build_upbit_exposure(
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    orders: Sequence[IntentChildOrder],
    filled_by_uuid: Mapping[str, Decimal],
) -> dict[str, Any]:
    """The exposure of an ``upbit_live`` intent. Quantities are exact decimals.

    Every submit not refused and not proven unsent counts in full (E1 "How caps
    count"), cancelled ones included. A v2 sell has a quantity cap only (B7); a
    v3 plan sell has both quantity and notional caps.
    """
    order_by_key = {order.idempotency_key: order for order in orders}
    listed: list[dict[str, Any]] = []
    for child in sorted(children, key=lambda row: row.child_id):
        if (
            child.state in NEVER_SENT_STATES
            or child.action != "submit"
            or child.quantity_decimal is None
            or child.limit_price_krw is None
        ):
            continue
        order = order_by_key.get(child.idempotency_key)
        uuid = None if order is None else order.order_uuid
        ledger_filled = filled_by_uuid.get(uuid, ZERO) if uuid else ZERO
        listed.append(
            {
                "root_idempotency_key": child.idempotency_key,
                "high_water_quantity": exact(child.quantity_decimal),
                "high_water_notional_krw": exact(
                    child_notional(child.quantity_decimal, child.limit_price_krw)
                ),
                "cancel_evidence": _upbit_cancel_evidence(order, ledger_filled),
            }
        )
    total_quantity, total_notional = sent_exposure(children)
    max_quantity = intent.max_quantity_decimal
    notional_capped = intent.side == "buy" or intent.schema_version == 3
    return {
        "basis": BASIS,
        "release": RELEASE,
        "cap": {
            "max_quantity": None if max_quantity is None else exact(max_quantity),
            "max_notional_krw": (
                str(intent.max_notional_krw) if notional_capped else None
            ),
        },
        "counted": {
            "quantity": exact(total_quantity),
            "notional_krw": exact(total_notional),
        },
        "remaining": {
            "quantity": (
                None
                if max_quantity is None
                else exact(max(ZERO, max_quantity - total_quantity))
            ),
            "notional_krw": (
                exact(max(ZERO, Decimal(intent.max_notional_krw) - total_notional))
                if notional_capped
                else None
            ),
        },
        "orders": listed,
    }


__all__ = ["BASIS", "RELEASE", "build_kis_exposure", "build_upbit_exposure"]

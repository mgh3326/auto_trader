"""Proof that an opening from an earlier day is still the position a close flattened.

Pure: the caller supplies the ledger rows and the broker history. Every fill on the
contract between the opening day and the closing day must be explained by the ledger.
One unexplained fill or order could have consumed the opening, so the answer is no.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from .history import (
    TerminalEvidence,
    futures_order_identity,
    order_proves_no_fill,
    proves_no_fill,
    row_contract,
    terminal_evidence,
)

#: Ledger states that already prove the order holds no position.
_NO_POSITION_STATUSES = ("rejected", "cancelled", "expired")


def _shows_fill(row: Any, item: dict[str, Any], quantity: Any, price: Any) -> bool:
    """The history row shows exactly this fill of the ledger row's order."""
    proof = terminal_evidence(
        item, broker_symbol=row.broker_symbol, side=row.side, quantity=row.quantity
    )
    return (
        proof is not None
        and proof.status == "filled"
        and (proof.quantity, proof.price) == (quantity, price)
    )


def carried_position_unbroken(
    *,
    opening: Any,
    closing: Any,
    closing_proof: TerminalEvidence,
    ledger_rows: Sequence[Any],
    history: Sequence[dict[str, Any]],
) -> bool:
    """True only when nothing but ``closing`` can have flattened ``opening``.

    ``ledger_rows`` are the lane's place rows for the contract. ``history`` must
    show ``closing`` as its own day's evidence (``closing_proof``) did, and show
    ``opening`` and every booked row with the fill already on the ledger.
    """
    symbol = closing.broker_symbol
    first_day, last_day = opening.trading_day, closing.trading_day
    rows = [
        row
        for row in ledger_rows
        if row.broker_symbol == symbol and first_day <= row.trading_day <= last_day
    ]
    rows_by_id: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in rows:
        identity = futures_order_identity(row.trading_day, row.broker_order_id)
        if identity is not None:
            rows_by_id[identity].append(row)

    history_by_id: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in history:
        if row_contract(item) not in (symbol, None):
            continue
        identity = futures_order_identity(item.get("ord_dt"), item.get("odno"))
        if identity is None:
            return False
        if first_day <= identity[0] <= last_day:
            history_by_id[identity].append(item)

    # Broker side: every order that filled, or still can, is one of ours and booked.
    for identity, items in history_by_id.items():
        if len(items) != 1:
            return False
        if proves_no_fill(items[0]):
            continue
        matches = rows_by_id.get(identity, [])
        if len(matches) != 1:
            return False
        row = matches[0]
        if row.id == closing.id:
            continue
        if row.id != opening.id and row.realized_pnl_krw is None:
            return False

    # Ledger side: booked fills reappear (the history covers them) and no other
    # order of ours is unresolved.
    for row in rows:
        identity = futures_order_identity(row.trading_day, row.broker_order_id)
        items = history_by_id.get(identity, []) if identity is not None else []
        if row.id == closing.id:
            if len(items) != 1 or not _shows_fill(
                row, items[0], closing_proof.quantity, closing_proof.price
            ):
                return False
        elif row.id == opening.id or row.realized_pnl_krw is not None:
            if len(items) != 1 or not _shows_fill(
                row, items[0], row.filled_qty, row.avg_fill_price
            ):
                return False
        elif row.status in _NO_POSITION_STATUSES:
            continue
        elif row.status not in ("accepted", "pending") or not order_proves_no_fill(
            items,
            broker_symbol=row.broker_symbol,
            side=row.side,
            quantity=row.quantity,
        ):
            return False
    return True

"""Evidence from the official VTTO5201R per-order output1 rows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from .constants import SLL_BUY_DVSN

# Require explicit terminal wording. Remaining or rejected quantity alone does
# not distinguish expiry, cancellation, rejection, or a working order.
_NO_FILL_TERMINALS = {"취소완료": "cancelled", "만료": "expired"}
#: A KRX derivative short code. Anything else does not name a contract.
_SHORT_CODE = re.compile(r"[0-9A-Z]{6,9}")


def _is_calendar_day(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def futures_order_identity(
    trading_day: object, order_no: object
) -> tuple[str, str] | None:
    """Return the exact KST-day/order identity when both parts are readable.

    An order date that is not a calendar day is unreadable: it can never be used
    to put a row outside the days being proven.
    """
    if (
        type(trading_day) is not str
        or re.fullmatch(r"[0-9]{8}", trading_day) is None
        or not _is_calendar_day(trading_day)
        or type(order_no) is not str
    ):
        return None
    normalized = order_no.strip()
    if re.fullmatch(r"[0-9]+", normalized) is None:
        return None
    return trading_day, normalized.lstrip("0") or "0"


def row_contract(row: dict[str, Any]) -> str | None:
    """The contract a history row positively names, without its padding.

    ``None`` means unknown: the row may belong to any contract. This only decides
    what a row can disturb; booking evidence still needs the exact symbol.
    """
    pdno = row.get("pdno")
    if not isinstance(pdno, str):
        return None
    code = pdno.strip()
    return code if _SHORT_CODE.fullmatch(code) else None


@dataclass(frozen=True)
class TerminalEvidence:
    status: str
    quantity: Decimal
    price: Decimal | None
    fee: Decimal | None
    #: When the order was sent. VTTO5201R output1 has no fill time.
    order_time: str


def _number(value: object) -> Decimal | None:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,12}(?:\.[0-9]{1,8})?", value.strip()
    ):
        return Decimal(value.strip())
    return None


def terminal_evidence(
    row: dict[str, Any], *, broker_symbol: str, side: str, quantity: Decimal
) -> TerminalEvidence | None:
    """Validate the facts after the caller has joined on order id and trade date."""
    if (
        row.get("pdno") != broker_symbol
        or row.get("sll_buy_dvsn_cd") != SLL_BUY_DVSN.get(side)
        or _number(row.get("ord_qty")) != quantity
        or quantity != 1
    ):
        return None
    filled = _number(row.get("tot_ccld_qty"))
    remaining = _number(row.get("qty"))
    price = _number(row.get("avg_idx"))
    fee = _number(row.get("fee"))  # fee_smtl belongs to output2 and is never allocated.
    if row.get("fee") not in (None, "") and fee is None:
        return None
    time = row.get("ord_tmd")
    if isinstance(time, str) and re.fullmatch(
        r"(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]", time
    ):
        if not "084500" <= time <= "154500":
            return None
    else:
        return None

    label = row.get("trad_dvsn_name")
    terminal = _NO_FILL_TERMINALS.get(label.strip()) if isinstance(label, str) else None
    if (
        filled == quantity
        and remaining == 0
        and _number(row.get("rjct_qty")) == 0
        and price is not None
        and price > 0
        and terminal is None
    ):
        return TerminalEvidence("filled", filled, price, fee, time)
    if terminal is not None and filled == 0 and remaining == 0 and price in (None, 0):
        return TerminalEvidence(terminal, filled, None, fee, time)
    return None


def proves_no_fill(row: dict[str, Any]) -> bool:
    """The row never filled and can no longer fill, so it cannot move a position.

    A working order (remaining quantity, not rejected) is not proof: it can still
    fill. An unreadable quantity or a fill price on a zero quantity is not proof.
    """
    if _number(row.get("tot_ccld_qty")) != 0:
        return False
    price = row.get("avg_idx")
    blank = price is None or (isinstance(price, str) and not price.strip())
    if not blank and _number(price) != 0:
        return False
    if _number(row.get("qty")) == 0:
        return True
    ordered = _number(row.get("ord_qty"))
    return (
        ordered is not None and ordered > 0 and _number(row.get("rjct_qty")) == ordered
    )


def order_proves_no_fill(
    rows: list[dict[str, Any]], *, broker_symbol: str, side: str, quantity: Decimal
) -> bool:
    """Exactly one history row for our order, matching it, that proves no fill."""
    if len(rows) != 1:
        return False
    row = rows[0]
    return (
        row.get("pdno") == broker_symbol
        and row.get("sll_buy_dvsn_cd") == SLL_BUY_DVSN.get(side)
        and _number(row.get("ord_qty")) == quantity
        and proves_no_fill(row)
    )

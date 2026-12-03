"""hk 8274 — the final cumulative fill of a live KIS order, recorded once (rule A).

A live order of an E1 level plan intent counts as settled only when

* a complete exact-order/day broker inquiry
  (``inquire_daily_order_domestic(require_complete=True)``) shows the order with
  nothing left open and gives its final cumulative executed quantity, zero included,
* and that quantity equals what ``execution_ledger_in_effect`` books for the order.

The fact is written to ``review.kis_live_final_fill_evidence`` where it is known
(:func:`record_final_fill`), append-only, and only when both agree. Readers
(:func:`read_live_settlement`) check the ledger again: a row whose ledger total has
since moved is not trusted. Nothing here reads absence as a fact: a missing row, a
cancel ACK, an empty ledger, an incomplete or ambiguous inquiry are all *unknown*.

This module never sends an order and never changes the reconciler (hk 8322).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    ChildState,
    _root_of,
)

logger = logging.getLogger(__name__)

#: Why :func:`final_fill_from_inquiry` or :func:`record_final_fill` wrote nothing.
REFUSAL_REASONS: Final[frozenset[str]] = frozenset(
    {
        "inquiry_incomplete",
        "order_not_found",
        "order_ambiguous",
        "order_mismatch",
        "order_still_open",
        "quantity_unreadable",
        "ledger_disagrees",
        "ledger_unreadable",
    }
)

_SIDE_CODES: Final = {"01": "sell", "02": "buy"}
_KST: Final = ZoneInfo("Asia/Seoul")


def _order_no(value: Any) -> str:
    text_ = str(value or "").strip()
    return text_.lstrip("0") if text_.isdigit() else text_


def _whole(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


@dataclass(frozen=True, slots=True)
class OrderKey:
    """The exact order a final fill is asked for."""

    root_key: str
    order_no: str
    order_day: date
    symbol: str
    side: str
    ordered_qty: int
    #: hk 8352: the account reference the intent was issued for. When set, the broker
    #: inquiry is bound to it (``p2_account_ref``): a client configured for another
    #: account raises, which reads as an incomplete inquiry and records nothing.
    account_ref: str | None = None


@dataclass(frozen=True, slots=True)
class FinalFill:
    key: OrderKey
    final_filled_qty: int
    inquiry_rows: int


class NoFinalFill(Exception):  # noqa: N818 - a refusal, not an error
    def __init__(self, reason: str) -> None:
        if reason not in REFUSAL_REASONS:
            raise ValueError(f"unknown final fill refusal {reason!r}")
        super().__init__(reason)
        self.reason = reason


def final_fill_from_inquiry(
    key: OrderKey, rows: Sequence[Mapping[str, Any]], *, complete: bool
) -> FinalFill:
    """Pure: the final cumulative fill of ``key`` from one broker inquiry, or refuse.

    The inquiry must be complete (every page read). Exactly one distinct reading of
    the order itself must be present (identical repeated rows across pages are one
    reading; two different cumulative snapshots of one order are ambiguous, never
    summed), with the same day, symbol, side and ordered quantity, and nothing
    remaining. A cancel or amend confirmation row pointing at the order must not
    show anything open either.
    """
    if not complete:
        raise NoFinalFill("inquiry_incomplete")
    wanted = _order_no(key.order_no)
    own: list[Mapping[str, Any]] = []
    linked: list[Mapping[str, Any]] = []
    for row in rows:
        if _order_no(row.get("odno")) == wanted:
            own.append(row)
        elif _order_no(row.get("orgn_odno")) == wanted:
            linked.append(row)
    if not own:
        raise NoFinalFill("order_not_found")
    readings = {
        (
            str(row.get("ord_dt") or "").strip(),
            str(row.get("pdno") or "").strip(),
            str(row.get("sll_buy_dvsn_cd") or "").strip(),
            _whole(row.get("ord_qty")),
            _whole(row.get("tot_ccld_qty")),
            _whole(row.get("rmn_qty")),
        )
        for row in own
    }
    if len(readings) != 1:
        raise NoFinalFill("order_ambiguous")
    ((day, symbol, side_code, ordered, filled, remaining),) = readings
    if (
        day != key.order_day.strftime("%Y%m%d")
        or symbol != key.symbol
        or _SIDE_CODES.get(side_code) != key.side
    ):
        raise NoFinalFill("order_mismatch")
    if ordered is None or filled is None or remaining is None:
        raise NoFinalFill("quantity_unreadable")
    if ordered != key.ordered_qty or filled > ordered:
        raise NoFinalFill("order_mismatch")
    if remaining != 0:
        raise NoFinalFill("order_still_open")
    for row in linked:
        left = _whole(row.get("rmn_qty"))
        if left is None:
            raise NoFinalFill("quantity_unreadable")
        if left != 0:
            raise NoFinalFill("order_still_open")
    return FinalFill(key=key, final_filled_qty=filled, inquiry_rows=len(own))


async def ledger_filled_qty(session: AsyncSession, key: OrderKey) -> int:
    """What ``execution_ledger_in_effect`` books for the exact live KIS order."""
    from app.services.execution_ledger.recorded_fills import (
        recorded_fill_rows_for_order,
    )
    from app.services.execution_ledger.supersede import supersede_provisional

    rows = await recorded_fill_rows_for_order(
        session,
        broker="kis",
        instrument_type="equity_kr",
        symbol=key.symbol,
        side=key.side,
        currency="KRW",
        broker_order_id=key.order_no,
        order_time=datetime(
            key.order_day.year, key.order_day.month, key.order_day.day, 12, tzinfo=_KST
        ),
    )
    # hk 8351 (r4789722445, r4789725829): a fill normally lands twice, as a websocket
    # row and as the reconciler's row (ROB-1379). A websocket row an authoritative row
    # of the same order covers is a duplicate and is not counted, so the total is the
    # broker's cumulative quantity and not twice it.
    kept, _ = supersede_provisional(rows)
    total = sum((row.filled_qty for row in kept), Decimal("0"))
    if total != total.to_integral_value() or total < 0:
        raise NoFinalFill("ledger_unreadable")
    return int(total)


InquiryReader = Callable[
    [OrderKey], Awaitable[tuple[Sequence[Mapping[str, Any]], bool]]
]
LedgerReader = Callable[[AsyncSession, OrderKey], Awaitable[int]]

_INSERT: Final = text(
    "INSERT INTO review.kis_live_final_fill_evidence "
    "(root_key, order_no, order_day, symbol, side, ordered_qty, final_filled_qty, "
    "ledger_filled_qty, inquiry_rows, observed_at) VALUES (:root_key, :order_no, "
    ":order_day, :symbol, :side, :ordered_qty, :final, :ledger, :rows, :observed_at) "
    "ON CONFLICT ON CONSTRAINT uq_kis_live_final_order DO NOTHING"
)


async def record_final_fill(
    session: AsyncSession,
    key: OrderKey,
    *,
    inquiry: InquiryReader,
    now: datetime,
    ledger: LedgerReader = ledger_filled_qty,
    dry_run: bool = False,
) -> FinalFill:
    """Read the broker once, compare with the ledger, and append the fact.

    Raises :class:`NoFinalFill` (nothing written) unless the inquiry proves the final
    cumulative fill and the ledger books exactly that. The caller owns the commit.
    ``dry_run`` (hk 8352) runs every step up to the write and returns the proven
    :class:`FinalFill` without issuing the INSERT: what a preview prints is exactly
    what the same call would record.
    """
    rows, complete = await inquiry(key)
    final = final_fill_from_inquiry(key, rows, complete=complete)
    try:
        booked = await ledger(session, key)
    except NoFinalFill:
        raise
    except Exception as exc:  # noqa: BLE001 - an unreadable ledger proves nothing
        logger.warning("ledger read failed: error_class=%s", type(exc).__name__)
        raise NoFinalFill("ledger_unreadable") from exc
    if booked != final.final_filled_qty:
        raise NoFinalFill("ledger_disagrees")
    if dry_run:
        return final
    await session.execute(
        _INSERT,
        {
            "root_key": key.root_key,
            "order_no": _order_no(key.order_no),
            "order_day": key.order_day,
            "symbol": key.symbol,
            "side": key.side,
            "ordered_qty": key.ordered_qty,
            "final": final.final_filled_qty,
            "ledger": booked,
            "rows": final.inquiry_rows,
            "observed_at": now,
        },
    )
    return final


def kis_inquiry_reader(client: Any) -> InquiryReader:
    """A complete exact-order/day KIS read. An exception or a short read is incomplete."""

    async def read(key: OrderKey) -> tuple[Sequence[Mapping[str, Any]], bool]:
        day = key.order_day.strftime("%Y%m%d")
        bound: dict[str, Any] = (
            {} if key.account_ref is None else {"p2_account_ref": key.account_ref}
        )
        try:
            rows = await client.inquire_daily_order_domestic(
                day,
                day,
                stock_code=key.symbol,
                order_number=key.order_no,
                is_mock=False,
                require_complete=True,
                **bound,
            )
        except Exception as exc:  # noqa: BLE001 - not complete, not a fact
            logger.warning(
                "final fill inquiry failed: error_class=%s", type(exc).__name__
            )
            return (), False
        return list(rows), True

    return read


# --- reading --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LiveSettled:
    root_key: str
    final_filled_qty: int


_SELECT: Final = text(
    "SELECT root_key, order_no, order_day, symbol, side, ordered_qty, "
    "final_filled_qty FROM review.kis_live_final_fill_evidence "
    "WHERE root_key = ANY(:roots) ORDER BY id"
)


async def read_live_settlement(
    session: AsyncSession,
    roots: Iterable[str],
    *,
    ledger: LedgerReader = ledger_filled_qty,
) -> dict[str, LiveSettled]:
    """The roots whose recorded final fill still equals the ledger.

    A root is in the result only when exactly one order is recorded for it and the
    ledger books exactly its final fill now. Everything else is not settled.
    """
    wanted = sorted(set(roots))
    if not wanted:
        return {}
    by_root: dict[str, list[tuple[OrderKey, int]]] = {}
    for row in (await session.execute(_SELECT, {"roots": wanted})).all():
        key = OrderKey(
            root_key=row.root_key,
            order_no=row.order_no,
            order_day=row.order_day,
            symbol=row.symbol,
            side=row.side,
            ordered_qty=int(row.ordered_qty),
        )
        by_root.setdefault(row.root_key, []).append((key, int(row.final_filled_qty)))
    settled: dict[str, LiveSettled] = {}
    for root, recorded in by_root.items():
        if len({(k.order_no, k.order_day) for k, _ in recorded}) != 1:
            continue  # two orders claimed for one root: not proven
        key, final = recorded[0]
        try:
            booked = await ledger(session, key)
        except Exception as exc:  # noqa: BLE001 - unreadable is not settled
            logger.warning("ledger read failed: error_class=%s", type(exc).__name__)
            continue
        if booked == final:
            settled[root] = LiveSettled(root, final)
    return settled


def live_order_roots(children: Sequence[ChildSnapshot]) -> set[str]:
    """Every order root a live intent may have placed, uncertain ones included."""
    by_key = {child.idempotency_key: child for child in children}
    return {
        _root_of(child.idempotency_key, by_key)
        for child in children
        if child.action in ("submit", "amend") and child.state not in NEVER_SENT_STATES
    }


def live_intent_unsettled(
    children: Sequence[ChildSnapshot], settled: Mapping[str, object]
) -> bool:
    """Whether an earlier live intent still has anything open or unknown.

    A ``sending`` or ``uncertain`` child is resolved only by the recorded final fill
    of its order root: a submit or amend through its own root, a cancel through the
    root it targets. Every order root must be settled.
    """
    by_key = {child.idempotency_key: child for child in children}
    for child in children:
        if child.state not in (ChildState.SENDING, ChildState.UNCERTAIN):
            continue
        if child.action == "cancel":
            target = child.target_idempotency_key
            root = None if target is None else _root_of(target, by_key)
        else:
            root = _root_of(child.idempotency_key, by_key)
        if root is None or root not in settled:
            return True
    return any(root not in settled for root in live_order_roots(children))


__all__ = [
    "REFUSAL_REASONS",
    "FinalFill",
    "LiveSettled",
    "NoFinalFill",
    "OrderKey",
    "final_fill_from_inquiry",
    "kis_inquiry_reader",
    "ledger_filled_qty",
    "live_intent_unsettled",
    "live_order_roots",
    "read_live_settlement",
    "record_final_fill",
]

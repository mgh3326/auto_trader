"""hk 8061 — a read-only look at the mock account's cash next to the local reservation.

The design session runs a mock buy and wants to see, at each step, what the broker
says it can still spend and what this system has set aside for earlier intents:

* ``before_submit`` — the intent is stored, nothing sent;
* ``after_accept`` — the broker accepted the order;
* ``after_partial_fill`` — part of it filled;
* ``after_cancel`` — the broker confirmed a cancel of the rest.

One snapshot is the broker's orderable cash (a balance read, never an order), the
reservation sum :func:`reserved_for_account` derives from the journal and the ledger,
and the hold of every intent split into what it may still send and what it sent that
the ledger has not finished — never the same cash in both parts. ``available_krw`` is
the figure the next funding round would use: cash minus the reservation.

Nothing here takes the account lock, writes a decision row, stores an intent or sends
anything: it only reads. That is also why it is a measurement and not a rule: whether
the mock host's orderable cash already nets an accepted buy is the open question of
hk 8027, and :func:`compare` puts the change in cash beside the change in the hold so
the two snapshots show it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from app.services.execution_intent_gateway.level_plan_funding import (
    CashReader,
    CashUnknown,
    Held,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    EvidenceReader,
    PlanSource,
    reserved_for_account,
)

STATES: Final[tuple[str, ...]] = (
    "before_submit",
    "after_accept",
    "after_partial_fill",
    "after_cancel",
)


@dataclass(frozen=True, slots=True)
class HoldLine:
    intent_id: str
    symbol: str
    basis: str
    amount_krw: int
    unsent_krw: int
    open_krw: int
    superseded: bool


@dataclass(frozen=True, slots=True)
class ReservationSnapshot:
    state: str
    taken_at: datetime
    #: ``None`` when the broker's cash could not be read as a number (never 0).
    cash_krw: int | None
    cash_read_at: datetime | None
    #: Why the cash is unknown (one of ``CASH_REASONS``), else ``None``.
    cash_reason: str | None
    reserved_krw: int
    #: ``cash_krw - reserved_krw``; ``None`` when the cash is unknown.
    available_krw: int | None
    holds: tuple[HoldLine, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "taken_at": self.taken_at.isoformat(),
            "cash_krw": self.cash_krw,
            "cash_read_at": None
            if self.cash_read_at is None
            else self.cash_read_at.isoformat(),
            "cash_reason": self.cash_reason,
            "reserved_krw": self.reserved_krw,
            "available_krw": self.available_krw,
            "holds": [
                {
                    "intent_id": line.intent_id,
                    "symbol": line.symbol,
                    "basis": line.basis,
                    "amount_krw": line.amount_krw,
                    "unsent_krw": line.unsent_krw,
                    "open_krw": line.open_krw,
                    "superseded": line.superseded,
                }
                for line in self.holds
            ],
        }


def hold_line(held: Held) -> HoldLine:
    return HoldLine(
        intent_id=str(held.intent_id),
        symbol=held.symbol,
        basis=held.basis,
        amount_krw=held.amount_krw,
        unsent_krw=held.unsent_krw,
        open_krw=held.open_krw,
        superseded=held.superseded,
    )


async def take_snapshot(
    source: PlanSource,
    evidence: EvidenceReader,
    cash: CashReader,
    *,
    state: str,
    now: datetime,
) -> ReservationSnapshot:
    """The cash and the reservation as they are now. Reads only."""
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}; one of {', '.join(STATES)}")
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    cash_krw: int | None = None
    cash_read_at: datetime | None = None
    cash_reason: str | None = None
    try:
        read = await cash.read()
        cash_krw, cash_read_at = read.orderable_krw, read.read_at
    except CashUnknown as unknown:
        cash_reason = unknown.reason
    book = await reserved_for_account(source, evidence, now=now)
    return ReservationSnapshot(
        state=state,
        taken_at=now,
        cash_krw=cash_krw,
        cash_read_at=cash_read_at,
        cash_reason=cash_reason,
        reserved_krw=book.total_krw,
        available_krw=None if cash_krw is None else cash_krw - book.total_krw,
        holds=tuple(hold_line(held) for held in book.held),
    )


def compare(
    before: dict[str, Any], after: dict[str, Any]
) -> dict[str, int | str | None]:
    """The change between two snapshots (``as_dict`` forms); ``None`` where unknown.

    ``cash_delta`` is the broker's change, ``reserved_delta`` the local hold's, and
    ``available_delta`` what the next funding round loses (or gains). When an
    accepted buy moves from unsent to open the hold does not change, so a negative
    ``cash_delta`` is the broker debiting it as well: the same notional is then
    counted in both numbers, and ``available_delta`` shows it twice.
    """

    def delta(key: str) -> int | None:
        a, b = before.get(key), after.get(key)
        return None if a is None or b is None else int(b) - int(a)

    cash_delta = delta("cash_krw")
    reading = "cash_unknown"
    if cash_delta is not None:
        reading = (
            "broker_cash_dropped"
            if cash_delta < 0
            else "broker_cash_rose"
            if cash_delta > 0
            else "broker_cash_unchanged"
        )
    return {
        "from": str(before.get("state")),
        "to": str(after.get("state")),
        "cash_delta": cash_delta,
        "reserved_delta": delta("reserved_krw"),
        "available_delta": delta("available_krw"),
        "reading": reading,
    }


__all__ = [
    "STATES",
    "HoldLine",
    "ReservationSnapshot",
    "compare",
    "hold_line",
    "take_snapshot",
]

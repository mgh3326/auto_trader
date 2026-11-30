"""Read-only view of the P4 live pilot journal (hk 7516).

The journal is ``review.binance_usdm_pilot_events``: ``claim:<key>`` rows hold
the intent, ``outcome:<key>`` rows hold terminal Binance evidence or a refusal.
This module only SELECTs; it never takes the pilot's advisory lock and never
writes, so reading cannot disturb a running live pilot.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.brokers.binance.usdm_demo_live_pair.constants import TERMINAL_STATUSES


class P4JournalError(ValueError):
    """The P4 journal row cannot be interpreted safely; the pair is skipped."""


@dataclass(frozen=True)
class P4Action:
    """One live P4 action that reached the venue, with its terminal evidence."""

    claim_key: str
    signal_id: str
    symbol: str
    side: str
    qty: Decimal
    is_exit: bool
    entry_key: str | None
    claim_time: str
    reference: Decimal
    limit_price: Decimal
    live_status: str
    live_qty: Decimal
    live_avg_price: Decimal
    live_notional: Decimal
    live_order_id: int
    live_update_time: int
    live_response_sha256: str


def _decimal(value: Any) -> Decimal:
    if not isinstance(value, str):
        raise P4JournalError("invalid_decimal")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        raise P4JournalError("invalid_decimal") from None
    if not parsed.is_finite():
        raise P4JournalError("invalid_decimal")
    return parsed


def action_from_events(
    claim: Mapping[str, Any], outcome: Mapping[str, Any] | None
) -> P4Action | None:
    """Return the mirror candidate for one claim, or ``None`` when not mirrored.

    Mirrored: the live order reached Binance and has terminal evidence (fill,
    cancel, expiry or rejection with an order id). Not mirrored: no outcome yet
    (still unresolved), or a pre-send refusal (no live order was ever sent).
    """
    if outcome is None or "reason" in outcome:
        return None
    if outcome.get("status") not in TERMINAL_STATUSES:
        return None
    if (
        type(outcome.get("order_id")) is not int
        or type(outcome.get("updateTime")) is not int
    ):
        raise P4JournalError("outcome_identity_missing")
    if claim.get("limit_price") is None or claim.get("reference") is None:
        raise P4JournalError("claim_envelope_missing")
    return P4Action(
        claim_key=str(claim["key"]),
        signal_id=str(claim["signal_id"]),
        symbol=str(claim["symbol"]),
        side=str(claim["side"]),
        qty=_decimal(claim["qty"]),
        is_exit=bool(claim["exit"]),
        entry_key=(None if claim.get("entry_key") is None else str(claim["entry_key"])),
        claim_time=str(claim["time"]),
        reference=_decimal(claim["reference"]),
        limit_price=_decimal(claim["limit_price"]),
        live_status=str(outcome["status"]),
        live_qty=_decimal(outcome["qty"]),
        live_avg_price=_decimal(outcome["avg_price"]),
        live_notional=_decimal(outcome["notional"]),
        live_order_id=int(outcome["order_id"]),
        live_update_time=int(outcome["updateTime"]),
        live_response_sha256=str(outcome["response_sha256"]),
    )


def _has_envelope(claim: Mapping[str, Any]) -> bool:
    return claim.get("limit_price") is not None and claim.get("reference") is not None


def skipped_claim_keys(events: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Claims with live evidence that predate the IOC envelope (cannot be mirrored)."""
    skipped: list[str] = []
    for event_key, claim in events.items():
        if not event_key.startswith("claim:") or _has_envelope(claim):
            continue
        outcome = events.get(f"outcome:{event_key.removeprefix('claim:')}")
        if outcome is not None and "reason" not in outcome:
            skipped.append(event_key.removeprefix("claim:"))
    return sorted(skipped)


def actions_from_events(events: Mapping[str, Mapping[str, Any]]) -> list[P4Action]:
    """Pure projection of the journal map into mirror candidates, oldest first.

    Claims that predate the IOC envelope are skipped here and listed by
    ``skipped_claim_keys``; corrupted outcome evidence still fails closed.
    """
    actions: list[P4Action] = []
    for event_key, claim in events.items():
        if not event_key.startswith("claim:") or not _has_envelope(claim):
            continue
        key = event_key.removeprefix("claim:")
        action = action_from_events(claim, events.get(f"outcome:{key}"))
        if action is not None:
            actions.append(action)
    return sorted(actions, key=lambda item: (item.claim_time, item.claim_key))


async def read_p4_events(
    session: AsyncSession, fingerprint: str
) -> dict[str, dict[str, Any]]:
    """SELECT-only read of every P4 journal event for one account fingerprint."""
    result = await session.execute(
        text(
            "SELECT event_key, details FROM review.binance_usdm_pilot_events "
            "WHERE fingerprint = :account"
        ),
        {"account": fingerprint},
    )
    return dict(result.tuples().all())


async def read_p4_actions(session: AsyncSession, fingerprint: str) -> list[P4Action]:
    return actions_from_events(await read_p4_events(session, fingerprint))

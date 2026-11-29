"""Dilution disclosures: classification, receipt time and the hold state (pure).

No database, network or clock here. Inputs are rows already read by ``data.py``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

from research.kr_disclosure_hold.spec import (
    DILUTION_PREFIXES,
    KST,
    MAJOR_REPORT_PREFIX,
    STATE_HELD,
    STATE_LATE_INGEST,
    STATE_NONE,
    STATE_NOT_COLLECTED,
    STATE_UNKNOWN_TIME,
)

_TAGS = re.compile(r"\s+|\[[^\]]*\]")
_HHMM = re.compile(r"[T ]([0-9]{2}):([0-9]{2})")


def dilution_kind(report_nm: str | None) -> str | None:
    """Name of the dilution kind a DART report belongs to, or ``None``."""
    cleaned = _TAGS.sub("", report_nm or "")
    cleaned = (
        cleaned.replace("·", "ㆍ").replace("･", "ㆍ").removeprefix(MAJOR_REPORT_PREFIX)
    )
    for kind, prefix in DILUTION_PREFIXES:
        if cleaned.startswith(prefix):
            return kind
    return None


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Receipt:
    """One dilution disclosure as the decision could have known it."""

    kind: str
    event_date: date
    receipt_at: datetime | None  # aware UTC; None when only the date is known
    precision: str  # "second" | "minute" | "date"
    first_received_at: datetime | None  # aware UTC, our first ingest of the row
    source: str  # "published_at" | "dart_receipt_time" | "date_only"
    symbol_basis: str | None = None  # v2: "stored" | "inferred_name_registry"


def receipt_from_row(row: Mapping[str, Any]) -> Receipt | None:
    """Build a ``Receipt`` from one ``market_events`` row, or ``None`` if not dilution.

    ``row`` keys: ``report_nm`` (or ``title``), ``event_date``, ``published_at``,
    ``published_precision``, ``rcept_dt_text`` (raw_payload_json.rcept_dt),
    ``first_received_at``.
    """
    kind = dilution_kind(row.get("report_nm") or row.get("title"))
    if kind is None:
        return None
    event_date = row["event_date"]
    published_at = row.get("published_at")
    precision = row.get("published_precision")
    first = row.get("first_received_at")
    first_utc = _aware_utc(first) if first is not None else None
    symbol_basis = row.get("symbol_basis")
    if published_at is not None and precision in ("minute", "second"):
        return Receipt(
            kind,
            event_date,
            _aware_utc(published_at),
            precision,
            first_utc,
            "published_at",
            symbol_basis,
        )
    match = _HHMM.search(str(row.get("rcept_dt_text") or ""))
    if match is not None:
        local = datetime.combine(
            event_date, time(int(match.group(1)), int(match.group(2))), KST
        )
        return Receipt(
            kind,
            event_date,
            local.astimezone(UTC),
            "minute",
            first_utc,
            "dart_receipt_time",
            symbol_basis,
        )
    return Receipt(
        kind, event_date, None, "date", first_utc, "date_only", symbol_basis
    )


def _single_state(receipt: Receipt, decision_at: datetime, decision_day: date) -> str:
    """State one disclosure contributes for one decision (before precedence)."""
    if receipt.event_date > decision_day:
        return STATE_NONE
    if receipt.receipt_at is not None:
        if receipt.receipt_at >= decision_at:
            return STATE_NONE
        available = receipt.receipt_at
        if receipt.first_received_at is not None:
            available = max(available, receipt.first_received_at)
        return STATE_HELD if available < decision_at else STATE_LATE_INGEST
    # Date precision only.
    if receipt.first_received_at is not None:
        if receipt.first_received_at < decision_at:
            return STATE_HELD
        return (
            STATE_LATE_INGEST
            if receipt.event_date < decision_day
            else STATE_UNKNOWN_TIME
        )
    if receipt.event_date < decision_day:
        return STATE_HELD
    return STATE_UNKNOWN_TIME


def hold_state(
    receipts: Iterable[Receipt],
    decision_at: datetime,
    decision_day: date,
    collection_complete: bool,
) -> tuple[str, tuple[str, ...]]:
    """Hold state of one candidate and the dilution kinds that made it ``held``.

    ``receipts`` must already be restricted to the hold window. The precedence is
    ``held > unknown_time > not_yet_collected > late_ingest > no_disclosure``. A
    collection gap is reported only when nothing proves a hold, because a gap
    means absence is not evidence.
    """
    states: set[str] = set()
    held_kinds: set[str] = set()
    for receipt in receipts:
        state = _single_state(receipt, _aware_utc(decision_at), decision_day)
        states.add(state)
        if state == STATE_HELD:
            held_kinds.add(receipt.kind)
    if STATE_HELD in states:
        return STATE_HELD, tuple(sorted(held_kinds))
    if STATE_UNKNOWN_TIME in states:
        return STATE_UNKNOWN_TIME, ()
    if not collection_complete:
        return STATE_NOT_COLLECTED, ()
    if STATE_LATE_INGEST in states:
        return STATE_LATE_INGEST, ()
    return STATE_NONE, ()


def window_receipts(
    receipts: Sequence[Receipt], window_days: Sequence[date]
) -> list[Receipt]:
    """Receipts whose event date falls in ``window_days`` (inclusive set)."""
    allowed = set(window_days)
    return [r for r in receipts if r.event_date in allowed]

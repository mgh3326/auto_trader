"""Stable event identities and immutable event-store records."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID, uuid5

_EVENT_NAMESPACE = UUID("a7080db3-87a8-4dc8-a284-90618c8464cb")
EVENT_KINDS = frozenset({"price", "disclosure", "news"})
EVENT_RELATIONS = frozenset({"direct", "sector", "market"})


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class CanonicalEventKey:
    scope: str
    market: str
    symbol: str
    venue: str
    session_date: date
    session_segment: str
    bar_start_utc: datetime
    price_kind: str

    def __post_init__(self) -> None:
        if self.bar_start_utc.utcoffset() is None:
            raise ValueError("Canonical event time must be timezone-aware")

    def as_dict(self) -> dict[str, str]:
        return {
            "scope": self.scope,
            "market": self.market,
            "symbol": self.symbol,
            "venue": self.venue,
            "session_date": self.session_date.isoformat(),
            "session_segment": self.session_segment,
            "bar_start_utc": self.bar_start_utc.astimezone(UTC).isoformat(),
            "price_kind": self.price_kind,
        }

    @property
    def event_id(self) -> UUID:
        digest = sha256(_canonical_json(self.as_dict()).encode()).hexdigest()
        return uuid5(_EVENT_NAMESPACE, digest)


@dataclass(frozen=True)
class Event:
    key: CanonicalEventKey
    kind: str
    event_time: datetime | None
    precision: str
    first_received_at: datetime | None
    detected_at: datetime
    relation: str
    payload: dict

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in EVENT_KINDS:
            raise ValueError("kind must be a supported event kind")
        if not isinstance(self.relation, str) or self.relation not in EVENT_RELATIONS:
            raise ValueError("relation must be a supported event relation")
        if not isinstance(self.precision, str) or not self.precision:
            raise ValueError("precision must be a non-empty string")
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be an object")
        for name, value in (
            ("event_time", self.event_time),
            ("first_received_at", self.first_received_at),
            ("detected_at", self.detected_at),
        ):
            if value is not None:
                if not isinstance(value, datetime):
                    raise ValueError(f"{name} must be a datetime or None")
                if value.utcoffset() is None:
                    raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True)
class Revision:
    event_id: UUID
    operation: str
    ref: str
    evidence_version: str
    payload: dict

    def __post_init__(self) -> None:
        if not self.operation.strip() or not self.ref.strip():
            raise ValueError("Revision requires an operation and evidence reference")
        if not self.evidence_version.strip():
            raise ValueError("Revision requires a stable evidence version")


@dataclass(frozen=True)
class EventRevision:
    event_id: UUID
    sequence: int
    changed_fields: tuple[str, ...]
    payload: dict
    stored_at: datetime


@dataclass(frozen=True)
class StoredEvent:
    original: Event
    event: Event
    revisions: tuple[EventRevision, ...]
    stored_at: datetime

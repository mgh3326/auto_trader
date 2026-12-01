"""Stable event identities and immutable event-store records."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID, uuid5

_EVENT_NAMESPACE = UUID("a7080db3-87a8-4dc8-a284-90618c8464cb")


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


@dataclass(frozen=True)
class EventRevision:
    event_id: UUID
    sequence: int
    changed_fields: tuple[str, ...]
    changes: dict
    stored_at: datetime


@dataclass(frozen=True)
class StoredEvent:
    event: Event
    revisions: tuple[EventRevision, ...]

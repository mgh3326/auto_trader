"""Detector-independent records and stable event identity."""

import json
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from uuid import UUID, uuid5

_NAMESPACE = UUID("a7080db3-87a8-4dc8-a284-90618c8464cb")


def fingerprint(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def identity(*parts: object) -> UUID:
    return uuid5(_NAMESPACE, fingerprint(parts))


@dataclass(frozen=True)
class Event:
    event_id: UUID
    symbol: str
    venue: str | None
    session: str | None
    kind: str
    event_time: datetime | None
    event_date: date
    precision: str
    first_received_at: datetime | None
    detected_at: datetime
    relation: str
    payload: dict
    reason: str | None = None

    @property
    def outcome(self) -> str:
        return "suppressed" if self.reason else "recorded"


@dataclass(frozen=True)
class Revision:
    event_id: UUID
    operation: str
    ref: str
    payload: dict

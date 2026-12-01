"""Detector-independent records and stable event identity."""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

_NAMESPACE = UUID("a7080db3-87a8-4dc8-a284-90618c8464cb")


def fingerprint(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def identity(*parts: object) -> UUID:
    return uuid5(_NAMESPACE, fingerprint(parts))


def price_event_id(
    scope: str,
    symbol: str,
    venue: str,
    day: date,
    session: str,
    bar_start: datetime,
) -> UUID:
    if bar_start.utcoffset() is None:
        raise ValueError("Price bar start requires a timezone")
    return identity(
        "price-v1",
        scope,
        "kr",
        symbol,
        venue,
        day,
        session,
        bar_start.astimezone(UTC),
        "trade_close",
    )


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
    evidence_version: str
    payload: dict

    def __post_init__(self) -> None:
        if not self.evidence_version.strip():
            raise ValueError("Revision requires a stable source evidence version")

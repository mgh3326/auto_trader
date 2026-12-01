"""Append-only persistence for canonical intraday events."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from .model import CanonicalEventKey, Event, EventRevision, Revision, StoredEvent

_MATERIAL_FIELDS = (
    "kind",
    "event_time",
    "precision",
    "first_received_at",
    "relation",
    "payload",
)
_TIMESTAMP_FIELDS = {"event_time", "first_received_at"}


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Event timestamps must be timezone-aware")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or type(value) in {str, int, float, bool}:
        return value
    return str(value)


def _json(value: Any) -> Any:
    return json.loads(
        json.dumps(_json_value(value), sort_keys=True, separators=(",", ":"))
    )


def _field_value(field: str, value: Any) -> Any:
    if field in _TIMESTAMP_FIELDS and isinstance(value, str):
        value = datetime.fromisoformat(value)
    return _json_value(value)


def _same_value(field: str, left: Any, right: Any) -> bool:
    return _same_json_value(_field_value(field, left), _field_value(field, right))


def _same_json_value(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if type(left) in {int, float} and type(right) in {int, float}:
        return Decimal(str(left)) == Decimal(str(right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _material(event: Event) -> dict[str, Any]:
    return {
        "kind": event.kind,
        "event_time": event.event_time,
        "precision": event.precision,
        "first_received_at": event.first_received_at,
        "relation": event.relation,
        "payload": _json(event.payload),
    }


def _key_from_row(row: Any) -> CanonicalEventKey:
    key_data = row["canonical_key"]
    return CanonicalEventKey(
        scope=key_data["scope"],
        market=key_data["market"],
        symbol=key_data["symbol"],
        venue=key_data["venue"],
        session_date=date.fromisoformat(key_data["session_date"]),
        session_segment=key_data["session_segment"],
        bar_start_utc=datetime.fromisoformat(key_data["bar_start_utc"]),
        price_kind=key_data["price_kind"],
    )


def _as_datetime(value: Any, field: str) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a datetime or ISO string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO string") from exc


def _base_material(row: Any) -> dict[str, Any]:
    return {field: row[field] for field in _MATERIAL_FIELDS}


def _fold_revisions(
    base: dict[str, Any], revisions: list[EventRevision]
) -> dict[str, Any]:
    current = base.copy()
    for revision in revisions:
        for field in revision.changed_fields:
            current[field] = revision.payload[field]
    return current


def _event_from_material(
    key: CanonicalEventKey, detected_at: datetime, material: dict[str, Any]
) -> Event:
    return Event(
        key=key,
        kind=material["kind"],
        event_time=_as_datetime(material["event_time"], "event_time"),
        precision=material["precision"],
        first_received_at=_as_datetime(
            material["first_received_at"], "first_received_at"
        ),
        detected_at=detected_at,
        relation=material["relation"],
        payload=material["payload"],
    )


async def _lock_event(db: AsyncSession, event_id: UUID) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"intraday-event:{event_id}"},
    )


async def _read_revisions(db: AsyncSession, event_id: UUID) -> list[EventRevision]:
    rows = (
        await db.execute(
            text("""
            SELECT event_id, sequence, changed_fields, payload, stored_at
            FROM review.intraday_event_revisions
            WHERE event_id = :event_id ORDER BY sequence
            """),
            {"event_id": event_id},
        )
    ).mappings()
    return [
        EventRevision(
            event_id=row["event_id"],
            sequence=row["sequence"],
            changed_fields=tuple(row["changed_fields"]),
            payload=row["payload"],
            stored_at=row["stored_at"],
        )
        for row in rows
    ]


async def _read_stored_row(db: AsyncSession, row: Any) -> StoredEvent:
    revisions = await _read_revisions(db, row["event_id"])
    key = _key_from_row(row)
    original = _event_from_material(key, row["detected_at"], _base_material(row))
    current = _event_from_material(
        key, row["detected_at"], _fold_revisions(_base_material(row), revisions)
    )
    return StoredEvent(original, current, tuple(revisions), row["stored_at"])


async def _select_event_by_key(db: AsyncSession, key: CanonicalEventKey) -> Any:
    return (
        (
            await db.execute(
                text("""
            SELECT event_id, canonical_key, kind, event_time, precision,
                   first_received_at, detected_at, relation, payload, stored_at
            FROM review.intraday_events WHERE canonical_key = :canonical_key
            """).bindparams(bindparam("canonical_key", type_=JSONB)),
                {"canonical_key": key.as_dict()},
            )
        )
        .mappings()
        .one_or_none()
    )


async def append_event(db: AsyncSession, event: Event) -> StoredEvent:
    """Append the immutable canonical event; identical retries return its record.

    Corrections belong in :func:`append_revision`, where a stable evidence key
    makes an old delivery idempotent after newer evidence has been stored.
    The caller owns the transaction.
    """
    key = event.key
    event_id = key.event_id
    await _lock_event(db, event_id)
    values = _material(event)
    await db.execute(
        text("""
        INSERT INTO review.intraday_events (
            event_id, canonical_key, market, scope, symbol, venue, session,
            kind, event_time, event_date, precision, first_received_at,
            detected_at, relation, payload
        ) VALUES (
            :event_id, :canonical_key, :market, :scope, :symbol, :venue,
            :session, :kind, :event_time, :event_date, :precision,
            :first_received_at, :detected_at, :relation, :payload
        ) ON CONFLICT (canonical_key) DO NOTHING
        """).bindparams(
            bindparam("canonical_key", type_=JSONB), bindparam("payload", type_=JSONB)
        ),
        {
            "event_id": event_id,
            "canonical_key": key.as_dict(),
            "market": key.market,
            "scope": key.scope,
            "symbol": key.symbol,
            "venue": key.venue,
            "session": key.session_segment,
            "kind": event.kind,
            "event_time": event.event_time,
            "event_date": key.session_date,
            "precision": event.precision,
            "first_received_at": event.first_received_at,
            "detected_at": event.detected_at,
            "relation": event.relation,
            "payload": values["payload"],
        },
    )
    row = await _select_event_by_key(db, key)
    if row is None or row["event_id"] != event_id:
        raise ValueError("Canonical event key resolved to an unexpected ID")
    original = _base_material(row)
    if any(
        not _same_value(field, original[field], values[field])
        for field in _MATERIAL_FIELDS
    ):
        raise ValueError("Canonical event key has conflicting immutable evidence")
    return await _read_stored_row(db, row)


async def append_revision(db: AsyncSession, revision: Revision) -> StoredEvent:
    """Append a material correction under its stable source evidence identity."""
    await _lock_event(db, revision.event_id)
    row = (
        (
            await db.execute(
                text("""
            SELECT event_id, canonical_key, kind, event_time, precision,
                   first_received_at, detected_at, relation, payload, stored_at
            FROM review.intraday_events WHERE event_id = :event_id
            """),
                {"event_id": revision.event_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("Cannot revise an unknown event")
    existing = (
        await db.execute(
            text("""
            SELECT payload FROM review.intraday_event_revision_receipts
            WHERE event_id = :event_id AND operation = :operation
              AND evidence_ref = :ref AND evidence_version = :version
            """),
            {
                "event_id": revision.event_id,
                "operation": revision.operation,
                "ref": revision.ref,
                "version": revision.evidence_version,
            },
        )
    ).scalar_one_or_none()
    requested = _json(revision.payload)
    if existing is not None:
        if not _same_value("payload", existing, requested):
            raise ValueError("Revision evidence identity has conflicting content")
        return await _read_stored_row(db, row)
    if not requested or any(field not in _MATERIAL_FIELDS for field in requested):
        raise ValueError("Revision payload must contain supported event fields")

    revisions = await _read_revisions(db, revision.event_id)
    current = _fold_revisions(_base_material(row), revisions)
    _event_from_material(_key_from_row(row), row["detected_at"], current | requested)
    changes = {
        field: value
        for field, value in requested.items()
        if not _same_value(field, current[field], value)
    }
    sequence = len(revisions) + 1 if changes else None
    if changes:
        await db.execute(
            text("""
            INSERT INTO review.intraday_event_revisions
                (event_id, sequence, operation, evidence_ref, evidence_version,
                 changed_fields, payload)
            VALUES (:event_id, :sequence, :operation, :ref, :version,
                    :changed_fields, :payload)
            """).bindparams(bindparam("payload", type_=JSONB)),
            {
                "event_id": revision.event_id,
                "sequence": sequence,
                "operation": revision.operation,
                "ref": revision.ref,
                "version": revision.evidence_version,
                "changed_fields": sorted(changes),
                "payload": requested,
            },
        )
    await db.execute(
        text("""
        INSERT INTO review.intraday_event_revision_receipts
            (event_id, operation, evidence_ref, evidence_version,
             payload, revision_sequence)
        VALUES (:event_id, :operation, :ref, :version, :payload, :sequence)
        """).bindparams(bindparam("payload", type_=JSONB)),
        {
            "event_id": revision.event_id,
            "operation": revision.operation,
            "ref": revision.ref,
            "version": revision.evidence_version,
            "payload": requested,
            "sequence": sequence,
        },
    )
    return await _read_stored_row(db, row)


async def get_event(db: AsyncSession, event_id: UUID) -> StoredEvent | None:
    """Read the initial event, its storage time, and its folded revisions."""
    row = (
        (
            await db.execute(
                text("""
            SELECT event_id, canonical_key, kind, event_time, precision,
                   first_received_at, detected_at, relation, payload, stored_at
            FROM review.intraday_events WHERE event_id = :event_id
            """),
                {"event_id": event_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return await _read_stored_row(db, row)

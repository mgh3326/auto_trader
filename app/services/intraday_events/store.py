"""Append-only persistence for canonical intraday events."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from .model import (
    CanonicalEventKey,
    Event,
    EventRevision,
    StoredEvent,
)


def _json(value: object) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _material(event: Event) -> dict[str, Any]:
    return {
        "kind": event.kind,
        "event_time": event.event_time,
        "precision": event.precision,
        "first_received_at": event.first_received_at,
        "relation": event.relation,
        "payload": _json(event.payload),
    }


def _as_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


async def _lock_event(db: AsyncSession, event_id: UUID) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"intraday-event:{event_id}"},
    )


async def append_event(db: AsyncSession, event: Event) -> StoredEvent:
    """Append an event or a revision when its canonical event materially changes.

    The caller owns the transaction. Repeating a write with unchanged material
    fields is idempotent, including after a prior revision.
    """
    key = event.key
    event_id = key.event_id
    await _lock_event(db, event_id)
    values = _material(event)
    result = await db.execute(
        text("""
        INSERT INTO review.intraday_events (
            event_id, canonical_key, market, scope, symbol, venue, session,
            kind, event_time, event_date, precision, first_received_at,
            detected_at, relation, payload
        ) VALUES (
            :event_id, :canonical_key, :market, :scope, :symbol, :venue,
            :session, :kind, :event_time, :event_date, :precision,
            :first_received_at, :detected_at, :relation, :payload
        ) ON CONFLICT (canonical_key) DO NOTHING RETURNING event_id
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
    inserted = result.scalar_one_or_none() is not None
    row = (
        (
            await db.execute(
                text("""
            SELECT event_id, canonical_key, market, scope, symbol, venue, session,
                   kind, event_time, event_date, precision, first_received_at,
                   detected_at, relation, payload
            FROM review.intraday_events WHERE canonical_key = :canonical_key
            """).bindparams(bindparam("canonical_key", type_=JSONB)),
                {"canonical_key": key.as_dict()},
            )
        )
        .mappings()
        .one()
    )
    if row["event_id"] != event_id:
        raise ValueError("Canonical event key resolved to an unexpected ID")
    base = {
        "kind": row["kind"],
        "event_time": row["event_time"],
        "precision": row["precision"],
        "first_received_at": row["first_received_at"],
        "relation": row["relation"],
        "payload": row["payload"],
    }
    revisions = await _read_revisions(db, event_id)
    current = base.copy()
    for revision in revisions:
        current.update(revision.changes)
    if not inserted:
        changes = {
            field: value
            for field, value in values.items()
            if _json(current[field]) != _json(value)
        }
        if changes:
            sequence = len(revisions) + 1
            await db.execute(
                text("""
                INSERT INTO review.intraday_event_revisions
                    (event_id, sequence, operation, evidence_ref,
                     evidence_version, changed_fields, payload)
                VALUES (:event_id, :sequence, 'updated', 'canonical-event',
                        :version, :changed_fields, :payload)
                """).bindparams(bindparam("payload", type_=JSONB)),
                {
                    "event_id": event_id,
                    "sequence": sequence,
                    "version": str(sequence),
                    "changed_fields": sorted(changes),
                    "payload": _json(changes),
                },
            )
            revisions = await _read_revisions(db, event_id)
    latest = base.copy()
    for revision in revisions:
        latest.update(revision.changes)
    stored = Event(
        key=key,
        kind=latest["kind"],
        event_time=_as_datetime(latest["event_time"]),
        precision=latest["precision"],
        first_received_at=_as_datetime(latest["first_received_at"]),
        detected_at=row["detected_at"],
        relation=latest["relation"],
        payload=latest["payload"],
    )
    return StoredEvent(stored, tuple(revisions))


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
            changes=row["payload"],
            stored_at=row["stored_at"],
        )
        for row in rows
    ]


async def get_event(db: AsyncSession, event_id: UUID) -> StoredEvent | None:
    row = (
        (
            await db.execute(
                text("""
            SELECT event_id, canonical_key, market, scope, symbol, venue, session,
                   kind, event_time, event_date, precision, first_received_at,
                   detected_at, relation, payload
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
    key_data = row["canonical_key"]
    key = CanonicalEventKey(
        scope=key_data["scope"],
        market=key_data["market"],
        symbol=key_data["symbol"],
        venue=key_data["venue"],
        session_date=date.fromisoformat(key_data["session_date"]),
        session_segment=key_data["session_segment"],
        bar_start_utc=datetime.fromisoformat(key_data["bar_start_utc"]),
        price_kind=key_data["price_kind"],
    )
    revisions = await _read_revisions(db, event_id)
    material = {
        "kind": row["kind"],
        "event_time": row["event_time"],
        "precision": row["precision"],
        "first_received_at": row["first_received_at"],
        "relation": row["relation"],
        "payload": row["payload"],
    }
    for revision in revisions:
        material.update(revision.changes)
    material["event_time"] = _as_datetime(material["event_time"])
    material["first_received_at"] = _as_datetime(material["first_received_at"])
    event = Event(key=key, detected_at=row["detected_at"], **material)
    return StoredEvent(event, tuple(revisions))

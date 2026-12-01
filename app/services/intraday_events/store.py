"""Append-only recorder persistence. The caller owns the transaction."""

import json
from dataclasses import asdict
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.intraday_events.model import (
    KST,
    Event,
    Revision,
    fingerprint,
    price_event_id,
)
from app.services.news_entity_matcher import match_kr_universe_symbols


def _json(value: dict) -> dict:
    return json.loads(json.dumps(value, default=str))


async def lock_scope(db: AsyncSession, scope: str, day: date) -> None:
    key = f"intraday-events:{scope}:{day}"
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
    )


async def append_run(
    db: AsyncSession,
    scope: str,
    start: datetime,
    end: datetime,
    detected: datetime,
    coverage: dict,
) -> None:
    await lock_scope(db, scope, start.astimezone(KST).date())
    await db.execute(
        text("""
        INSERT INTO review.intraday_event_runs
            (run_id, scope, range_start, range_end, detected_at, coverage)
        VALUES (:id, :scope, :start, :end, :detected, :coverage)
        """).bindparams(bindparam("coverage", type_=JSONB)),
        {
            "id": uuid4(),
            "scope": scope,
            "start": start,
            "end": end,
            "detected": detected,
            "coverage": _json(coverage),
        },
    )


async def append_event(db: AsyncSession, scope: str, event: Event) -> Event:
    if event.reason is not None:
        raise ValueError("Suppressed evaluations belong to the run ledger")
    if event.kind == "price" and (
        event.venue is None
        or event.session is None
        or event.event_time is None
        or event.event_id
        != price_event_id(
            scope,
            event.symbol,
            event.venue,
            event.event_date,
            event.session,
            event.event_time,
        )
    ):
        raise ValueError("Price event requires its canonical price ID")
    await lock_scope(db, scope, event.event_date)
    values = asdict(event) | {"scope": scope, "payload": _json(event.payload)}
    result = await db.execute(
        text("""
        INSERT INTO review.intraday_events (
            event_id, market, scope, symbol, venue, session, kind, event_time,
            event_date, precision, first_received_at, detected_at, relation, payload
        ) VALUES (
            :event_id, 'kr', :scope, :symbol, :venue, :session, :kind, :event_time,
            :event_date, :precision, :first_received_at, :detected_at, :relation, :payload
        ) ON CONFLICT (event_id) DO NOTHING RETURNING event_id
        """).bindparams(bindparam("payload", type_=JSONB)),
        values,
    )
    if result.scalar_one_or_none() is not None:
        await db.execute(
            text("""
            INSERT INTO review.intraday_event_outcomes (event_id, outcome, reason)
            VALUES (:event_id, :outcome, :reason)
            """),
            {
                "event_id": event.event_id,
                "outcome": event.outcome,
                "reason": event.reason,
            },
        )
        return event
    original = (
        (
            await db.execute(
                text("""
        SELECT e.event_id, e.scope, e.symbol, e.venue, e.session, e.kind,
               e.event_time, e.event_date, e.precision, e.first_received_at,
               e.detected_at, e.relation, e.payload, o.reason,
               e.payload = :payload AS payload_matches
        FROM review.intraday_events e
        JOIN review.intraday_event_outcomes o USING (event_id)
        WHERE e.event_id = :id
        """).bindparams(bindparam("payload", type_=JSONB)),
                {"id": event.event_id, "payload": values["payload"]},
            )
        )
        .mappings()
        .one()
    )
    stored = dict(original)
    if not stored.pop("payload_matches") or any(
        value != values[key]
        for key, value in stored.items()
        if key not in {"detected_at", "payload"}
    ):
        raise ValueError("Event ID has conflicting immutable evidence")
    stored.pop("scope")
    return Event(**stored)


def _disclosure_version(event: Event) -> str:
    return fingerprint(
        {
            key: event.payload.get(key)
            for key in (
                "title",
                "category",
                "filing_kind",
                "contract_amount_krw",
                "annual_revenue_krw",
                "annual_revenue_source_id",
                "source_ids",
                "material_revised_at",
            )
        }
        | {
            "event_time": event.event_time.astimezone(UTC)
            if event.event_time
            else None,
            "precision": event.precision,
        }
    )


async def append_disclosure(
    db: AsyncSession,
    scope: str,
    event: Event,
    *,
    allow_new: bool = True,
    reconcile_day: date | None = None,
) -> Event | None:
    original = (
        (
            await db.execute(
                text("""
        SELECT e.event_id, e.symbol, e.venue, e.session, e.kind, e.event_time,
               e.event_date, e.precision, e.first_received_at, e.detected_at,
               e.relation, e.payload, o.reason, e.scope
        FROM review.intraday_events e
        JOIN review.intraday_event_outcomes o USING (event_id)
        WHERE e.event_id = :id
        """),
                {"id": event.event_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if original is None:
        if not allow_new or (
            reconcile_day is not None and event.event_date != reconcile_day
        ):
            return None
        return await append_event(db, scope, event)
    values = dict(original)
    if values.pop("scope") != scope or values["kind"] != "disclosure":
        raise ValueError("Disclosure ID has conflicting immutable identity")
    saved = Event(**values)
    if reconcile_day is not None and saved.event_date != reconcile_day:
        return None
    version = _disclosure_version(event)
    if version != _disclosure_version(saved):
        await append_revision(
            db,
            Revision(
                event.event_id,
                "disclosure_correction",
                str(event.event_id),
                version,
                {
                    "evidence": event.payload,
                    "event_time": event.event_time,
                    "first_received_at": event.first_received_at,
                    "precision": event.precision,
                },
            ),
        )
    return saved


async def append_revision(db: AsyncSession, revision: Revision) -> None:
    partition = (
        await db.execute(
            text(
                "SELECT scope, event_date FROM review.intraday_events WHERE event_id = :id"
            ),
            {"id": revision.event_id},
        )
    ).one()
    await lock_scope(db, partition.scope, partition.event_date)
    payload = _json(revision.payload)
    await db.execute(
        text("""
        INSERT INTO review.intraday_event_revisions
            (event_id, sequence, operation, evidence_ref, evidence_version, payload)
        SELECT :id, COALESCE(max(sequence), 0) + 1, :operation, :ref, :version, :payload
        FROM review.intraday_event_revisions WHERE event_id = :id
        ON CONFLICT (event_id, operation, evidence_ref, evidence_version) DO NOTHING
        """).bindparams(bindparam("payload", type_=JSONB)),
        {
            "id": revision.event_id,
            "operation": revision.operation,
            "ref": revision.ref,
            "version": revision.evidence_version,
            "payload": payload,
        },
    )


def news_match_invalidated(previous: dict, symbol: str, text: str) -> bool:
    dictionary = previous.get("name_dictionary") or ()
    if (
        previous.get("matcher_version") != "kr-full-name-v1"
        or not previous.get("matched_text_digest")
        or previous["matched_text_digest"] == fingerprint(text)
        or not any(code == symbol for code, _ in dictionary)
    ):
        return False
    return all(
        match.symbol != symbol for match in match_kr_universe_symbols(text, dictionary)
    )


async def retract_evidence(
    db: AsyncSession,
    event_id: UUID,
    ref: str,
    symbol: str,
    matched_text: str,
    revised_at: datetime,
) -> bool:
    """Reconcile the pinned article version. Return whether this ref is blocked."""
    row = (
        (
            await db.execute(
                text("""
        SELECT sequence, operation, payload FROM review.intraday_event_revisions
        WHERE event_id = :event_id AND evidence_ref = :ref
          AND operation IN ('evidence_linked', 'evidence_retracted')
        ORDER BY sequence DESC LIMIT 1
        """),
                {"event_id": event_id, "ref": ref},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return False
    if row["operation"] == "evidence_retracted":
        invalidated_at = row["payload"].get("content_revised_at")
        if invalidated_at is None or revised_at <= datetime.fromisoformat(
            invalidated_at
        ):
            return True
        pinned = row["payload"].get("pinned_match", {})
        dictionary = pinned.get("name_dictionary", ())
        return pinned.get("matcher_version") != "kr-full-name-v1" or not any(
            match.symbol == symbol
            for match in match_kr_universe_symbols(matched_text, dictionary)
        )
    if not news_match_invalidated(row["payload"]["evidence"], symbol, matched_text):
        return False
    await append_revision(
        db,
        Revision(
            event_id,
            "evidence_retracted",
            ref,
            fingerprint((row["sequence"], revised_at, matched_text)),
            {
                "retracted_sequence": row["sequence"],
                "pinned_match": row["payload"]["evidence"],
                "reason": "news_relation_retracted",
                "content_revised_at": revised_at,
            },
        ),
    )
    return True


async def price_rows(db: AsyncSession, scope: str, day) -> list[Event]:
    rows = (
        await db.execute(
            text("""
        SELECT e.event_id, e.symbol, e.venue, e.session, e.kind, e.event_time,
               e.event_date, e.precision, e.first_received_at, e.detected_at,
               e.relation, e.payload, o.reason
        FROM review.intraday_events e
        JOIN review.intraday_event_outcomes o USING (event_id)
        WHERE e.scope = :scope AND e.event_date = :day AND e.kind = 'price'
          AND o.outcome = 'recorded'
        ORDER BY e.event_time, e.event_id
        """),
            {"scope": scope, "day": day},
        )
    ).mappings()
    return [Event(**row) for row in rows]

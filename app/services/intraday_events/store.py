"""Append-only recorder persistence. The caller owns the transaction."""

import json
from dataclasses import asdict
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.intraday_events.detect import Event, Revision, fingerprint
from app.services.news_entity_matcher import match_kr_universe_symbols


def _json(value: dict) -> dict:
    return json.loads(json.dumps(value, default=str))


async def lock_scope(db: AsyncSession, scope: str, day: str) -> None:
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
        SELECT e.detected_at, e.payload, o.reason, e.first_received_at,
               e.event_time, e.precision, e.relation
        FROM review.intraday_events e
        JOIN review.intraday_event_outcomes o USING (event_id)
        WHERE e.event_id = :id
        """),
                {"id": event.event_id},
            )
        )
        .mappings()
        .one()
    )
    material = ("payload", "reason", "event_time", "precision", "relation")
    old = {key: original[key] for key in material}
    new = {key: values[key] for key in material}
    if event.kind == "price":
        # Optional tape enrichment and changing universe provenance do not
        # revise a crossing. The original evidence remains part of its run.
        for view in (old, new):
            view["payload"] = {
                key: value
                for key, value in view["payload"].items()
                if not key.startswith("book_") and key != "universe_evidence"
            }
    if old != new:
        operation = (
            "source_correction" if event.kind != "price" else "price_input_conflict"
        )
        await append_revision(
            db, Revision(event.event_id, operation, str(event.event_id), new)
        )
    return Event(**(asdict(event) | dict(original)))


async def append_revision(db: AsyncSession, revision: Revision) -> None:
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
            "version": fingerprint(payload),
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


async def retract_evidence(db: AsyncSession, event_id: UUID, item: Event) -> None:
    ref = str(item.event_id)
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
    if (
        row is not None
        and row["operation"] == "evidence_linked"
        and news_match_invalidated(
            row["payload"]["evidence"], item.symbol, item.payload["matched_text"]
        )
    ):
        await append_revision(
            db,
            Revision(
                event_id,
                "evidence_retracted",
                ref,
                {
                    "retracted_sequence": row["sequence"],
                    "reason": item.reason,
                    "content_revised_at": item.payload["content_revised_at"],
                },
            ),
        )


async def price_rows(
    db: AsyncSession, scope: str, day, symbols: set[str]
) -> list[Event]:
    rows = (
        await db.execute(
            text("""
        SELECT e.event_id, e.symbol, e.venue, e.session, e.kind, e.event_time,
               e.event_date, e.precision, e.first_received_at, e.detected_at,
               e.relation, e.payload, o.reason
        FROM review.intraday_events e
        JOIN review.intraday_event_outcomes o USING (event_id)
        WHERE e.scope = :scope AND e.event_date = :day AND e.kind = 'price'
          AND o.outcome = 'recorded' AND e.symbol IN :symbols
        ORDER BY e.event_time, e.event_id
        """).bindparams(bindparam("symbols", expanding=True)),
            {"scope": scope, "day": day, "symbols": sorted(symbols)},
        )
    ).mappings()
    return [Event(**row) for row in rows]

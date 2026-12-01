"""Canonical event store contract tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.intraday_events.model import CanonicalEventKey, Event
from app.services.intraday_events.store import append_event, get_event

_NOW = datetime(2026, 11, 26, 5, 50, tzinfo=UTC)


def _key(scope: str = "fixture") -> CanonicalEventKey:
    return CanonicalEventKey(
        scope=scope,
        market="kr",
        symbol="005930",
        venue="KRX",
        session_date=date(2026, 11, 26),
        session_segment="KRX_REGULAR",
        bar_start_utc=_NOW,
        price_kind="trade_close",
    )


def _event(key: CanonicalEventKey | None = None, **changes) -> Event:
    values = {
        "key": key or _key(),
        "kind": "price",
        "event_time": _NOW,
        "precision": "minute",
        "first_received_at": _NOW + timedelta(minutes=1),
        "detected_at": _NOW + timedelta(minutes=1),
        "relation": "direct",
        "payload": {"close": "103.125"},
    }
    return Event(**(values | changes))


def test_canonical_key_normalizes_time_offsets_and_rejects_naive_time():
    key = _key()
    same_instant = replace(key, bar_start_utc=_NOW.astimezone(ZoneInfo("Asia/Seoul")))
    assert key.event_id == same_instant.event_id
    with pytest.raises(ValueError, match="timezone-aware"):
        CanonicalEventKey(
            "fixture",
            "kr",
            "005930",
            "KRX",
            key.session_date,
            "KRX_REGULAR",
            _NOW.replace(tzinfo=None),
            "trade_close",
        )


def test_canonical_key_includes_scope_symbol_and_venue():
    key = _key()
    assert replace(key, scope="forward").event_id != key.event_id
    assert replace(key, symbol="000660").event_id != key.event_id
    assert replace(key, venue="NXT").event_id != key.event_id


@pytest_asyncio.fixture
async def writer_db(db_session):
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.begin() as guard:
        await guard.execute(text("SELECT pg_advisory_xact_lock(78070001)"))
        async with engine.begin() as setup:
            await setup.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
            raw = await setup.get_raw_connection()
            await raw.driver_connection.execute("""
                CREATE TABLE review.intraday_events (
                    event_id uuid PRIMARY KEY,
                    canonical_key jsonb NOT NULL UNIQUE,
                    market text NOT NULL, scope text NOT NULL, symbol text NOT NULL,
                    venue text NOT NULL, session text NOT NULL, kind text NOT NULL,
                    event_time timestamptz, event_date date NOT NULL,
                    precision text NOT NULL, first_received_at timestamptz,
                    detected_at timestamptz NOT NULL, relation text NOT NULL,
                    payload jsonb NOT NULL,
                    stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
                );
                CREATE TABLE review.intraday_event_revisions (
                    event_id uuid NOT NULL REFERENCES review.intraday_events(event_id),
                    sequence integer NOT NULL,
                    operation text NOT NULL, evidence_ref text NOT NULL,
                    evidence_version text NOT NULL,
                    changed_fields text[] NOT NULL,
                    payload jsonb NOT NULL,
                    stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    PRIMARY KEY (event_id, sequence),
                    UNIQUE (event_id, operation, evidence_ref, evidence_version)
                );
                CREATE FUNCTION review.intraday_events_reject_mutation()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
                END $$;
                CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
                    ON review.intraday_events FOR EACH STATEMENT
                    EXECUTE FUNCTION review.intraday_events_reject_mutation();
                CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
                    ON review.intraday_event_revisions FOR EACH STATEMENT
                    EXECUTE FUNCTION review.intraday_events_reject_mutation();
            """)
        try:
            yield db_session
        finally:
            await db_session.rollback()
            async with engine.begin() as cleanup:
                await cleanup.execute(
                    text("""
                    DROP TABLE review.intraday_event_revisions,
                        review.intraday_events
                """)
                )
                await cleanup.execute(
                    text("DROP FUNCTION review.intraday_events_reject_mutation()")
                )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_round_trip_is_idempotent_and_appends_material_changes(
    writer_db,
):
    event = _event()
    async with writer_db.begin():
        first = await append_event(writer_db, event)
        assert first.event.key.event_id == event.key.event_id
        assert first.revisions == ()

    async with writer_db.begin():
        retry = await append_event(
            writer_db, _event(detected_at=_NOW + timedelta(minutes=2))
        )
        assert retry.event.detected_at == event.detected_at
        assert retry.revisions == ()

    async with writer_db.begin():
        corrected = await append_event(writer_db, _event(payload={"close": "104.250"}))
        assert corrected.event.payload == {"close": "104.250"}
        assert len(corrected.revisions) == 1
        assert corrected.revisions[0].changed_fields == ("payload",)

    async with writer_db.begin():
        retry_correction = await append_event(
            writer_db, _event(payload={"close": "104.250"})
        )
        assert len(retry_correction.revisions) == 1
        loaded = await get_event(writer_db, event.key.event_id)
        assert loaded == retry_correction
        assert (
            await writer_db.scalar(text("SELECT count(*) FROM review.intraday_events"))
            == 1
        )
        assert (
            await writer_db.scalar(
                text("SELECT count(*) FROM review.intraday_event_revisions")
            )
            == 1
        )
        with pytest.raises(DBAPIError, match="append-only"):
            await writer_db.execute(
                text("UPDATE review.intraday_events SET payload = '{}'::jsonb")
            )

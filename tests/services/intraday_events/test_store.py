"""Canonical event store contract tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.intraday_events.model import CanonicalEventKey, Event, Revision
from app.services.intraday_events.store import (
    _same_value,
    append_event,
    append_revision,
    get_event,
)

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


def test_material_comparison_normalizes_instants_and_preserves_json_types():
    kst = _NOW.astimezone(ZoneInfo("Asia/Seoul"))
    assert _same_value("event_time", _NOW, kst)
    assert not _same_value("payload", {"nested": [True]}, {"nested": [1]})
    assert _same_value("payload", {"nested": [1e20]}, {"nested": [10**20]})


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"kind": "typo"}, "kind"),
        ({"relation": None}, "relation"),
        ({"precision": 1}, "precision"),
        ({"payload": "not-an-object"}, "payload"),
        ({"event_time": 123}, "event_time"),
    ],
)
def test_event_rejects_values_outside_the_store_contract(changes, message):
    with pytest.raises(ValueError, match=message):
        replace(_event(), **changes)


def test_migration_marks_contract_and_locks_both_tables_before_downgrade_check():
    migration = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261201_hk7807_intraday_events.py"
    ).read_text()
    assert migration.splitlines()[2] == "# expand-contract: contract-step 7807"
    assert "CREATE SCHEMA" not in migration
    assert "op.create_table(" in migration
    assert "GRANT USAGE ON SCHEMA review TO at_factortrail_reader" in migration
    assert "LOCK TABLE review.intraday_event_revision_receipts," in migration
    assert migration.index("LOCK TABLE") < migration.index(
        "IF EXISTS (SELECT FROM review.intraday_events)"
    )


@pytest_asyncio.fixture
async def writer_db(db_session):
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)

    def install_migration(connection):
        import importlib.util

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        path = Path(__file__).resolve().parents[3] / (
            "alembic/versions/20261201_hk7807_intraday_events.py"
        )
        spec = importlib.util.spec_from_file_location("hk7807_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()

    async with engine.begin() as guard:
        await guard.execute(text("SELECT pg_advisory_xact_lock(78070001)"))
        async with engine.begin() as setup:
            await setup.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
            await setup.run_sync(install_migration)
        try:
            yield db_session
        finally:
            await db_session.rollback()
            async with engine.begin() as cleanup:
                await cleanup.execute(
                    text("""
                    DROP TABLE review.intraday_event_revision_receipts,
                        review.intraday_event_revisions,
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
    kst = ZoneInfo("Asia/Seoul")
    event = _event(
        event_time=_NOW.astimezone(kst),
        first_received_at=(_NOW + timedelta(minutes=1)).astimezone(kst),
        payload={"value": True},
    )
    async with writer_db.begin():
        first = await append_event(writer_db, event)
        assert first.event.key.event_id == event.key.event_id
        assert first.revisions == ()

    async with writer_db.begin():
        retry = await append_event(
            writer_db, replace(event, detected_at=_NOW + timedelta(minutes=2))
        )
        assert retry.event.detected_at == event.detected_at
        assert retry.revisions == ()

    async with writer_db.begin():
        no_op = await append_revision(
            writer_db,
            Revision(
                event.key.event_id,
                "correction",
                "fixture-source",
                "v1",
                {"payload": {"value": True}},
            ),
        )
        assert no_op.event.payload == {"value": True}
        assert no_op.revisions == ()

    async with writer_db.begin():
        corrected = await append_revision(
            writer_db,
            Revision(
                event.key.event_id,
                "correction",
                "fixture-source",
                "v2",
                {"payload": {"value": 2}},
            ),
        )
        assert corrected.event.payload == {"value": 2}
        assert len(corrected.revisions) == 1
        assert corrected.revisions[0].changed_fields == ("payload",)
        assert corrected.original.payload == {"value": True}
        assert corrected.stored_at is not None

    async with writer_db.begin():
        replay_no_op = await append_revision(
            writer_db,
            Revision(
                event.key.event_id,
                "correction",
                "fixture-source",
                "v1",
                {"payload": {"value": True}},
            ),
        )
        assert replay_no_op.event.payload == {"value": 2}
        with pytest.raises(ValueError, match="conflicting content"):
            await append_revision(
                writer_db,
                Revision(
                    event.key.event_id,
                    "correction",
                    "fixture-source",
                    "v1",
                    {"payload": {"value": False}},
                ),
            )
        newest = await append_revision(
            writer_db,
            Revision(
                event.key.event_id,
                "correction",
                "fixture-source",
                "v3",
                {"payload": {"value": 1}},
            ),
        )
        stale_retry = await append_revision(
            writer_db,
            Revision(
                event.key.event_id,
                "correction",
                "fixture-source",
                "v2",
                {"payload": {"value": 2}},
            ),
        )
        assert stale_retry.event.payload == {"value": 1}
        assert stale_retry.original.payload == {"value": True}
        assert type(newest.event.payload["value"]) is int
        assert len(stale_retry.revisions) == 2
        assert (await append_event(writer_db, event)).event.payload == {"value": 1}
        loaded = await get_event(writer_db, event.key.event_id)
        assert loaded == stale_retry
        assert (
            await writer_db.scalar(text("SELECT count(*) FROM review.intraday_events"))
            == 1
        )
        assert (
            await writer_db.scalar(
                text("SELECT count(*) FROM review.intraday_event_revisions")
            )
            == 2
        )
        assert (
            await writer_db.scalar(
                text("SELECT count(*) FROM review.intraday_event_revision_receipts")
            )
            == 3
        )
        with pytest.raises(ValueError, match="conflicting immutable evidence"):
            await append_event(writer_db, _event(payload={"value": False}))
    with pytest.raises(DBAPIError, match="append-only"):
        async with writer_db.begin():
            await writer_db.execute(
                text("UPDATE review.intraday_events SET payload = '{}'::jsonb")
            )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_append_retry_accepts_large_float_payload(writer_db):
    event = _event(_key("large-float"), payload={"value": 1e20})
    async with writer_db.begin():
        first = await append_event(writer_db, event)
        retry = await append_event(
            writer_db, replace(event, detected_at=_NOW + timedelta(minutes=2))
        )
        assert first.event.payload["value"] == 10**20
        assert retry.event.payload["value"] == 10**20
        assert retry.event.detected_at == event.detected_at


@pytest.mark.integration
@pytest.mark.asyncio
async def test_invalid_revision_values_do_not_write_revisions_or_receipts(writer_db):
    event = _event()
    invalid = (
        ({"kind": "typo"}, "kind"),
        ({"relation": None}, "relation"),
        ({"precision": 1}, "precision"),
        ({"payload": "not-an-object"}, "payload"),
        ({"event_time": 123}, "event_time"),
        ({"event_time": "2026-11-26T05:50:00"}, "timezone-aware"),
    )
    async with writer_db.begin():
        await append_event(writer_db, event)
        for index, (payload, message) in enumerate(invalid):
            with pytest.raises(ValueError, match=message):
                await append_revision(
                    writer_db,
                    Revision(
                        event.key.event_id,
                        "correction",
                        "invalid-source",
                        f"v{index}",
                        payload,
                    ),
                )
            assert (
                await writer_db.scalar(
                    text("SELECT count(*) FROM review.intraday_event_revisions")
                )
                == 0
            )
            assert (
                await writer_db.scalar(
                    text("SELECT count(*) FROM review.intraday_event_revision_receipts")
                )
                == 0
            )

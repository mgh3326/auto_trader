"""Reduced recorder contract. PostgreSQL integration cases run in CI."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.intraday_events.model import Event, Revision, price_event_id
from app.services.intraday_events.recorder import KST
from app.services.intraday_events.store import append_event, append_revision, append_run

NOW = datetime(2026, 11, 26, 10, tzinfo=KST)
_SCOPE = "fixture"
_DRAFT = (
    Path(__file__).resolve().parents[3]
    / "docs/design/migration-drafts/hk7711-intraday-events.sql"
)


def fixture_event(symbol="005930"):
    return Event(
        price_event_id(_SCOPE, symbol, "KRX", NOW.date(), "KRX_REGULAR", NOW),
        symbol,
        "KRX",
        "KRX_REGULAR",
        "price",
        NOW,
        NOW.date(),
        "minute",
        NOW,
        NOW,
        "direct",
        {"price": Decimal("103.125000000000000001")},
    )


@pytest_asyncio.fixture
async def writer_db(db_session):
    from app.core.db import engine

    # Shared CI databases serialize the draft fixture. Other tests use isolated
    # workers or unrelated tables. Only drop objects this fixture created.
    async with engine.begin() as guard:
        await guard.execute(text("SELECT pg_advisory_xact_lock(77110001)"))
        async with engine.begin() as setup:
            await setup.execute(text("SELECT 1"))
            raw = await setup.get_raw_connection()
            await raw.driver_connection.execute(_DRAFT.read_text())
        try:
            yield db_session
        finally:
            await db_session.rollback()
            async with engine.begin() as cleanup:
                await cleanup.execute(
                    text("""
                    DROP TABLE review.intraday_event_revisions,
                        review.intraday_event_outcomes, review.intraday_events,
                        review.intraday_event_runs
                """)
                )
                await cleanup.execute(
                    text("DROP FUNCTION review.intraday_events_reject_mutation()")
                )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_preserves_initial_row_on_conflict(writer_db):
    fixture = fixture_event()
    initial = replace(fixture, payload=fixture.payload | {"value": 1e23})
    async with writer_db.begin():
        await append_run(writer_db, _SCOPE, NOW, NOW + timedelta(minutes=1), NOW, {})
        await append_event(writer_db, _SCOPE, initial)
    async with writer_db.begin():
        retry = await append_event(
            writer_db,
            _SCOPE,
            replace(
                initial,
                event_time=NOW.astimezone(UTC),
                detected_at=NOW + timedelta(minutes=3),
            ),
        )
        assert retry.detected_at == NOW
        assert retry.payload == {"price": "103.125000000000000001", "value": 10**23}
        with pytest.raises(ValueError, match="conflicting immutable evidence"):
            await append_event(
                writer_db,
                _SCOPE,
                replace(initial, payload=initial.payload | {"value": int(1e23)}),
            )
        with pytest.raises(ValueError, match="conflicting immutable evidence"):
            await append_event(
                writer_db, _SCOPE, replace(initial, payload={"price": 999})
            )

        assert (
            await writer_db.scalar(text("SELECT count(*) FROM review.intraday_events"))
            == 1
        )
        assert (
            await writer_db.scalar(
                text("SELECT outcome FROM review.intraday_event_outcomes")
            )
            == "recorded"
        )
        assert (
            await writer_db.scalar(
                text("SELECT count(*) FROM review.intraday_event_runs")
            )
            == 1
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_retry_serializes_revisions_and_rolls_back_atomically(writer_db):
    from app.core.db import AsyncSessionLocal

    event = fixture_event()
    async with writer_db.begin():
        await append_event(writer_db, _SCOPE, event)
        await writer_db.execute(
            text("""
            ALTER TABLE review.intraday_event_outcomes
            ADD CHECK (event_id = CAST('00000000-0000-0000-0000-000000000000' AS uuid)) NOT VALID
        """)
        )

    async def write(ref, clock=NOW):
        async with AsyncSessionLocal() as session, session.begin():
            await append_revision(
                session,
                Revision(
                    event.event_id,
                    "correction",
                    ref,
                    "source-v1",
                    {"verified_at": clock},
                ),
            )

    await asyncio.gather(write("first"), write("second"))
    await write("first", NOW + timedelta(minutes=1))
    with pytest.raises(IntegrityError):
        async with writer_db.begin():
            await append_event(writer_db, _SCOPE, fixture_event("000660"))
    async with writer_db.begin():
        rows = (
            await writer_db.execute(
                text("""
            SELECT sequence, evidence_ref FROM review.intraday_event_revisions ORDER BY sequence
        """)
            )
        ).all()
        assert [row.sequence for row in rows] == [1, 2]
        assert {row.evidence_ref for row in rows} == {"first", "second"}
        assert (
            await writer_db.scalar(text("SELECT count(*) FROM review.intraday_events"))
            == 1
        )
        assert (
            await writer_db.scalar(
                text("SELECT count(*) FROM review.intraday_event_outcomes")
            )
            == 1
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_writer_rejects_suppression_and_table_mutation(writer_db):
    async with writer_db.begin():
        with pytest.raises(ValueError, match="run ledger"):
            await append_event(
                writer_db, _SCOPE, replace(fixture_event(), reason="late")
            )
        assert (
            await writer_db.scalar(text("SELECT count(*) FROM review.intraday_events"))
            == 0
        )

    for query in (
        "UPDATE review.intraday_events SET payload = '{}'::jsonb",
        "DELETE FROM review.intraday_event_outcomes",
        "TRUNCATE review.intraday_event_revisions",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            async with writer_db.begin():
                await writer_db.execute(text(query))


def test_price_identity_normalizes_offsets_and_rejects_naive_time():
    kst_id = price_event_id(_SCOPE, "005930", "KRX", NOW.date(), "KRX_REGULAR", NOW)
    assert kst_id == price_event_id(
        _SCOPE, "005930", "KRX", NOW.date(), "KRX_REGULAR", NOW.astimezone(UTC)
    )
    with pytest.raises(ValueError, match="timezone"):
        price_event_id(
            _SCOPE, "005930", "KRX", NOW.date(), "KRX_REGULAR", NOW.replace(tzinfo=None)
        )


@pytest.mark.asyncio
async def test_conflicting_retry_raises_and_identical_retry_keeps_first_detection():
    from dataclasses import asdict
    from unittest.mock import AsyncMock, Mock

    original = fixture_event()
    stored = asdict(original) | {
        "scope": _SCOPE,
        "payload": {"price": str(original.payload["price"])},
    }
    insert = Mock()
    insert.scalar_one_or_none.return_value = None
    existing = Mock()
    existing.mappings.return_value.one.side_effect = [
        stored | {"payload_matches": True},
        stored | {"payload_matches": False},
    ]
    session = Mock(execute=AsyncMock(side_effect=[None, insert, existing] * 2))
    assert (
        await append_event(
            session, _SCOPE, replace(original, detected_at=NOW + timedelta(minutes=1))
        )
    ).detected_at == NOW
    with pytest.raises(ValueError, match="conflicting immutable evidence"):
        await append_event(session, _SCOPE, replace(original, payload={"price": 999}))


@pytest.mark.asyncio
async def test_revision_conflict_key_uses_stable_source_version():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    partition = Mock()
    partition.one.return_value = SimpleNamespace(scope=_SCOPE, event_date=NOW.date())
    session = Mock(execute=AsyncMock(side_effect=[partition, None, None] * 2))
    first = Revision(
        fixture_event().event_id,
        "evidence_linked",
        "article",
        payload={"verified_at": NOW},
        evidence_version="article-version-1",
    )
    await append_revision(session, first)
    await append_revision(
        session, replace(first, payload={"verified_at": NOW + timedelta(seconds=5)})
    )
    writes = session.execute.await_args_list[2::3]
    assert [write.args[1]["version"] for write in writes] == ["article-version-1"] * 2
    assert writes[0].args[1]["payload"] != writes[1].args[1]["payload"]


@pytest.mark.asyncio
async def test_nested_json_boolean_and_number_are_conflicting_evidence():
    from dataclasses import asdict
    from unittest.mock import AsyncMock, Mock

    original = replace(fixture_event(), payload={"rules": [{"passed": True}]})
    insert = Mock()
    insert.scalar_one_or_none.return_value = None
    existing = Mock()
    existing.mappings.return_value.one.return_value = asdict(original) | {
        "scope": _SCOPE,
        "payload_matches": False,
    }
    session = Mock(execute=AsyncMock(side_effect=[None, insert, existing]))
    with pytest.raises(ValueError, match="conflicting immutable evidence"):
        await append_event(
            session, _SCOPE, replace(original, payload={"rules": [{"passed": 1}]})
        )


@pytest.mark.asyncio
async def test_numeric_retry_uses_jsonb_comparison_instead_of_decoded_value():
    from dataclasses import asdict
    from unittest.mock import AsyncMock, Mock

    original = replace(fixture_event(), payload={"value": 1e23})
    stored = asdict(original) | {"scope": _SCOPE, "payload": {"value": 10**23}}
    insert = Mock()
    insert.scalar_one_or_none.return_value = None

    async def execute(statement, params):
        sql = str(statement)
        if "pg_advisory_xact_lock" in sql:
            return None
        if "INSERT INTO review.intraday_events" in sql:
            return insert
        result = Mock()
        compares_payload = "e.payload = :payload AS payload_matches" in sql
        result.mappings.return_value.one.return_value = stored | (
            {"payload_matches": True} if compares_payload else {}
        )
        if compares_payload:
            assert params["payload"] == original.payload
        return result

    session = Mock(execute=AsyncMock(side_effect=execute))
    assert (await append_event(session, _SCOPE, original)).payload == stored["payload"]


@pytest.mark.asyncio
async def test_cli_clamps_run_end_to_invocation_time(monkeypatch, capsys):
    import sys
    from contextlib import asynccontextmanager
    from types import ModuleType, SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.intraday_events import recorder
    from scripts import intraday_event_recorder as cli

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(begin=session)

    db = ModuleType("app.core.db")
    db.AsyncSessionLocal = session
    monkeypatch.setitem(sys.modules, "app.core.db", db)
    monkeypatch.setattr(cli, "datetime", Clock)
    capture = AsyncMock(return_value=["recorded-event"])
    monkeypatch.setattr(recorder, "record_day", capture)
    args = SimpleNamespace(
        start=NOW.replace(hour=0) - timedelta(days=1),
        end=NOW.replace(hour=0) + timedelta(days=1),
        policy=cli.DEFAULT_POLICY,
        book_tape=None,
    )
    await cli.run(args)
    completed, partial = capture.await_args_list
    assert completed.args[3] == NOW.replace(hour=0)
    assert partial.args[3] == NOW
    assert partial.args[4] == NOW
    assert capsys.readouterr().err == f"Partial day through {NOW.isoformat()}\n"

    capture.reset_mock()
    await cli.run(SimpleNamespace(**(vars(args) | {"start": args.end})))
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_retraction_blocks_only_invalidated_or_older_article_versions():
    from unittest.mock import AsyncMock, Mock

    from app.services.intraday_events.store import retract_evidence

    result = Mock()
    result.mappings.return_value.one_or_none.return_value = {
        "sequence": 2,
        "operation": "evidence_retracted",
        "payload": {
            "content_revised_at": str(NOW),
            "pinned_match": {
                "matcher_version": "kr-full-name-v1",
                "name_dictionary": [["005930", "Samsung"]],
            },
        },
    }
    db = Mock(execute=AsyncMock(return_value=result))
    args = (db, fixture_event().event_id, "article-1", "005930", "Samsung")
    assert await retract_evidence(*args, NOW)
    assert await retract_evidence(*args, NOW - timedelta(minutes=1))
    assert not await retract_evidence(*args, NOW + timedelta(minutes=1))

    assert await retract_evidence(
        db, args[1], args[2], args[3], "No matching company", NOW + timedelta(minutes=1)
    )


@pytest.mark.asyncio
async def test_disclosure_revenue_version_and_day_bound(monkeypatch):
    from dataclasses import asdict
    from unittest.mock import AsyncMock, Mock

    from app.services.intraday_events import store

    original = replace(
        fixture_event(),
        kind="disclosure",
        payload={
            "annual_revenue_krw": "10000",
            "annual_revenue_source_id": 7,
        },
    )
    result = Mock()
    result.mappings.return_value.one_or_none.return_value = asdict(original) | {
        "scope": _SCOPE
    }
    db = Mock(execute=AsyncMock(return_value=result))
    revision = AsyncMock()
    monkeypatch.setattr(store, "append_revision", revision)
    assert await store.append_disclosure(db, _SCOPE, original) == original
    revision.assert_not_awaited()
    changed = replace(
        original, payload=original.payload | {"annual_revenue_source_id": 8}
    )
    assert (
        await store.append_disclosure(
            db, _SCOPE, changed, reconcile_day=original.event_date + timedelta(days=1)
        )
        is None
    )
    revision.assert_not_awaited()
    assert (
        await store.append_disclosure(
            db, _SCOPE, changed, reconcile_day=original.event_date
        )
        == original
    )
    revision.assert_awaited_once()
    assert (
        revision.await_args.args[1].payload["evidence"]["annual_revenue_source_id"] == 8
    )

"""Reduced recorder contract. PostgreSQL integration cases run in CI."""

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.intraday_events.model import Event, Revision, price_event_id
from app.services.intraday_events.recorder import KST
from app.services.intraday_events.store import append_event, append_revision, append_run
from scripts.intraday_event_recorder import main

NOW = datetime(2026, 11, 26, 10, tzinfo=KST)
_SCOPE = "fixture"
_DRAFT = (
    Path(__file__).resolve().parents[3]
    / "docs/design/migration-drafts/hk7711-intraday-events.sql"
)


def test_cli_reports_capture_unavailable_before_db_access(monkeypatch, capsys):
    target = ModuleType("app.core.db")
    calls = []

    def unexpected_session():
        calls.append("session")
        pytest.fail("Inert recorder opened a session")

    target.AsyncSessionLocal = unexpected_session
    monkeypatch.setitem(sys.modules, "app.core.db", target)
    status = main(["--day", "2026-11-25"], invoked_at=NOW)
    output = capsys.readouterr()
    assert status == 1
    assert output.err == "capture_unavailable\n"
    assert (
        output.out
        == "2026-11-25T00:00:00+09:00 | 2026-11-26T00:00:00+09:00 | complete\n"
    )
    assert calls == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["--day", "2026-11-26"],
            [
                "2026-11-26T00:00:00+09:00 | 2026-11-26T10:00:00+09:00 | partial",
            ],
        ),
        (
            [
                "--start",
                "2026-11-25T23:59:00+09:00",
                "--end",
                "2026-11-26T11:00:00+09:00",
            ],
            [
                "2026-11-25T23:59:00+09:00 | 2026-11-26T00:00:00+09:00 | complete",
                "2026-11-26T00:00:00+09:00 | 2026-11-26T10:00:00+09:00 | partial",
            ],
        ),
        (
            [
                "--start",
                "2026-11-25T14:59:00+00:00",
                "--end",
                "2026-11-25T15:00:00+00:00",
            ],
            [
                "2026-11-25T23:59:00+09:00 | 2026-11-26T00:00:00+09:00 | complete",
            ],
        ),
    ],
)
def test_cli_clamps_run_end_to_invocation_time(argv, expected, capsys):
    assert main(argv, invoked_at=NOW) == 1
    assert capsys.readouterr().out.splitlines() == expected


def test_cli_rejects_future_day(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--day", "2026-11-27"], invoked_at=NOW)
    output = capsys.readouterr()
    assert exc.value.code == 2
    assert "nonempty time range starting in the past" in output.err
    assert output.out == ""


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
    initial = fixture_event()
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
        assert retry.payload == {"price": "103.125000000000000001"}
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
    existing.mappings.return_value.one.return_value = stored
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
        "scope": _SCOPE
    }
    session = Mock(execute=AsyncMock(side_effect=[None, insert, existing]))
    with pytest.raises(ValueError, match="conflicting immutable evidence"):
        await append_event(
            session, _SCOPE, replace(original, payload={"rules": [{"passed": 1}]})
        )

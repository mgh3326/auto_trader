"""CI-only PostgreSQL contracts for the signal tables (hk 8600, 8773, 8968).

The KR tables come from the hk 8600 migration's own DDL, installed once per
database when they are missing; barlab writes ``public.kr_signal_runs`` and
``public.kr_signal_events`` now, so tests seed those two with plain INSERTs.
The coin tables come from the hk 8773 DDL and stay in ``research``; they are
still AT's confirmed-signal write surface. Every test uses fresh definition
versions, so rows committed by earlier tests (the tables are insert-only) never
collide with it. Refusals run in their own savepoint, so the seeded row
survives each one and every trigger is exercised against a real target.
"""

from __future__ import annotations

import importlib.util
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.kr_signals import reader, store
from app.services.kr_signals.definitions import DEFINITIONS_V1, Definition
from app.services.kr_signals.rules import Event
from tests._research_public import adrop_relation, amove_to_public

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261209_hk8600_kr_signals.py"
)
_COIN_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261212_hk8773_coin_signals.py"
)
SESSION = date(2090, 1, 5)


@pytest_asyncio.fixture
async def signal_tables(db_session):
    spec = importlib.util.spec_from_file_location("hk8600_kr_signals_db", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await db_session.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
    connection = await db_session.connection()
    ddl = {
        "kr_signal_definitions": (module._CREATE_DEFINITIONS, ()),
        "kr_signal_runs": (module._CREATE_RUNS, (module._CREATE_RUN_INDEX,)),
        "kr_signal_events": (module._CREATE_EVENTS, (module._CREATE_INDEX,)),
    }
    present = [
        (
            await db_session.execute(
                text("SELECT to_regclass(:ref) IS NOT NULL"),
                {"ref": f"public.{name}"},
            )
        ).scalar_one()
        for name in ddl
    ]
    if not all(present):
        for name in ddl:
            await adrop_relation(connection, f"public.{name}")
            await adrop_relation(connection, f"research.{name}")
        for statement, extras in ddl.values():
            await connection.exec_driver_sql(statement)
            for extra in extras:
                await connection.exec_driver_sql(extra)
        # Guards fire on the research table; they travel with it on the move.
        for guard in module.GUARD_DDL:
            await connection.exec_driver_sql(guard)
        # hk 8716: the migration DDL still creates the tables in research. Move
        # only after every child table has bound its research.* references.
        await amove_to_public(connection, *ddl)
    await db_session.commit()
    return module


@pytest_asyncio.fixture
async def coin_tables(db_session, signal_tables):
    """``research.coin_signal_*`` from the hk 8773 DDL; they stay in research."""
    spec = importlib.util.spec_from_file_location(
        "hk8773_coin_signals_db", _COIN_MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    connection = await db_session.connection()
    names = (
        "coin_signal_definitions",
        "coin_signal_runs",
        "coin_signal_events",
    )
    present = [
        (
            await db_session.execute(
                text("SELECT to_regclass(:ref) IS NOT NULL"),
                {"ref": f"research.{name}"},
            )
        ).scalar_one()
        for name in names
    ]
    if not all(present):
        for name in names:
            await adrop_relation(connection, f"research.{name}")
        for statement in (
            module._CREATE_DEFINITIONS,
            module._CREATE_RUNS,
            module._CREATE_EVENTS,
            module._CREATE_INDEX,
            module._CREATE_RUN_INDEX,
        ):
            await connection.exec_driver_sql(statement)
        # The insert-only guard function is hk 8600's; signal_tables installed it.
        await connection.exec_driver_sql(signal_tables.GUARD_DDL[0])
        for name in names:
            await connection.exec_driver_sql(
                f"DROP TRIGGER IF EXISTS trg_{name}_insert_only ON research.{name}"
            )
            await connection.exec_driver_sql(
                f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE "
                f"ON research.{name} FOR EACH ROW EXECUTE FUNCTION "
                "research.kr_signals_reject_mutation()"
            )
            await connection.exec_driver_sql(
                f"DROP TRIGGER IF EXISTS trg_{name}_no_truncate ON research.{name}"
            )
            await connection.exec_driver_sql(
                f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE "
                f"ON research.{name} FOR EACH STATEMENT EXECUTE FUNCTION "
                "research.kr_signals_reject_mutation()"
            )
    await db_session.commit()
    return module


@pytest_asyncio.fixture
async def candidate_scoring_table(db_session):
    def ensure_table(connection):
        if connection.scalar(
            text("SELECT to_regclass('review.candidate_scoring_runs') IS NOT NULL")
        ):
            return
        migration = _MIGRATION.with_name("20261130_hk7457_candidate_scoring.py")
        spec = importlib.util.spec_from_file_location(
            "hk7457_candidate_scoring", migration
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()

    # The reader shares this transaction. Session teardown rolls back the DDL
    # so later candidate-scoring tests can exercise their own migration.
    connection = await db_session.connection()
    await connection.run_sync(ensure_table)


def _version() -> str:
    return f"v{uuid4().int % 10**12}"


def _definitions(version: str, *, near_pct: str | None = None) -> dict[str, Definition]:
    defs = {
        name: replace(definition, version=version)
        for name, definition in DEFINITIONS_V1.items()
    }
    if near_pct is not None:
        high = defs["high52"]
        defs["high52"] = replace(high, params={**high.params, "near_pct": near_pct})
    return defs


async def _coin_run(db_session, version: str) -> tuple[int, object]:
    return await store.insert_run(
        db_session,
        session_date=SESSION,
        input_basis_at=None,
        last_good_receipt_at=None,
        definition_versions=dict.fromkeys(("high52", "vol", "rs"), version),
        backfilled=True,
        universe_basis="test",
        counts={"universe": 1},
        undeterminable={"high52": {}, "vol": {}, "rs": {}},
    )


def _coin_event(symbol: str = "KRW-BTC") -> Event:
    return Event(symbol, "high52", "near", {"pct": "-0.0100"})


_INSERT_KR_RUN = text(
    """
    INSERT INTO public.kr_signal_runs (
        session_date, computed_at, input_basis_at, last_good_receipt_at,
        definition_versions, backfilled, universe_basis, counts, undeterminable
    ) VALUES (
        :session_date, clock_timestamp(), :input_basis_at, :last_good_receipt_at,
        CAST(:definition_versions AS jsonb), :backfilled, 'test',
        CAST(:counts AS jsonb), CAST(:undeterminable AS jsonb)
    )
    RETURNING id, computed_at
    """
)


async def _seed_kr_run(
    db_session,
    *,
    session_date: date,
    definition_versions: dict[str, str],
    backfilled: bool,
    input_basis_at: datetime | None = None,
    last_good_receipt_at: datetime | None = None,
) -> tuple[int, datetime]:
    """What barlab's writer stores; AT has no kr run/event writer any more."""
    row = (
        await db_session.execute(
            _INSERT_KR_RUN,
            {
                "session_date": session_date,
                "input_basis_at": input_basis_at,
                "last_good_receipt_at": last_good_receipt_at,
                "definition_versions": json.dumps(definition_versions),
                "backfilled": backfilled,
                "counts": json.dumps({"universe": 1}),
                "undeterminable": json.dumps({"high52": {}, "vol": {}, "rs": {}}),
            },
        )
    ).one()
    return int(row.id), row.computed_at


async def _seed_kr_event(
    db_session,
    *,
    run_id: int,
    session_date: date,
    symbol: str,
    definition_version: str,
    first_captured_at: datetime,
) -> None:
    await db_session.execute(
        text(
            """
            INSERT INTO public.kr_signal_events (
                run_id, session_date, symbol, signal, stage, definition_version,
                signal_values, first_captured_at
            ) VALUES (
                :run_id, :session_date, :symbol, 'high52', 'near',
                :definition_version, CAST(:signal_values AS jsonb),
                :first_captured_at
            )
            """
        ),
        {
            "run_id": run_id,
            "session_date": session_date,
            "symbol": symbol,
            "definition_version": definition_version,
            "signal_values": json.dumps({"pct": "-0.0100"}),
            "first_captured_at": first_captured_at,
        },
    )


@pytest.mark.asyncio
async def test_definitions_are_idempotent_and_drift_is_refused(
    db_session, signal_tables
) -> None:
    version = _version()
    defs = _definitions(version)
    await store.ensure_definitions(db_session, defs)
    await store.ensure_definitions(db_session, defs)  # a second call writes nothing
    count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM public.kr_signal_definitions WHERE version = :v"
            ),
            {"v": version},
        )
    ).scalar_one()
    assert count == 3
    drifted = _definitions(version, near_pct="0.04")
    with pytest.raises(store.DefinitionDrift):
        await store.ensure_definitions(db_session, drifted)


@pytest.mark.asyncio
async def test_a_rerun_keeps_the_first_capture_and_inserts_zero_events(
    db_session, coin_tables
) -> None:
    version = _version()
    await store.ensure_definitions(db_session, _definitions(version), market="coin")
    versions = dict.fromkeys(("high52", "vol", "rs"), version)
    first_run, first_at = await _coin_run(db_session, version)
    assert (
        await store.insert_events(
            db_session,
            run_id=first_run,
            session_date=SESSION,
            first_captured_at=first_at,
            definition_versions=versions,
            events=[_coin_event()],
        )
        == 1
    )
    second_run, second_at = await _coin_run(db_session, version)
    assert (
        await store.insert_events(
            db_session,
            run_id=second_run,
            session_date=SESSION,
            first_captured_at=second_at,
            definition_versions=versions,
            events=[_coin_event()],
        )
        == 0
    )
    row = (
        await db_session.execute(
            text(
                "SELECT run_id, first_captured_at FROM research.coin_signal_events "
                "WHERE definition_version = :v"
            ),
            {"v": version},
        )
    ).one()
    assert row.run_id == first_run
    assert row.first_captured_at == first_at


@pytest.mark.asyncio
async def test_update_delete_and_truncate_are_refused_on_every_table(
    db_session, signal_tables, coin_tables
) -> None:
    version = _version()
    await store.ensure_definitions(db_session, _definitions(version))
    versions = dict.fromkeys(("high52", "vol", "rs"), version)
    run_id, at = await _seed_kr_run(
        db_session,
        session_date=SESSION,
        definition_versions=versions,
        backfilled=True,
    )
    await _seed_kr_event(
        db_session,
        run_id=run_id,
        session_date=SESSION,
        symbol="000001",
        definition_version=version,
        first_captured_at=at,
    )
    await store.ensure_definitions(db_session, _definitions(version), market="coin")
    coin_run, coin_at = await _coin_run(db_session, version)
    await store.insert_events(
        db_session,
        run_id=coin_run,
        session_date=SESSION,
        first_captured_at=coin_at,
        definition_versions=versions,
        events=[_coin_event()],
    )
    await db_session.commit()
    attempts = (
        "UPDATE public.kr_signal_definitions SET basis = 'specified' "
        "WHERE version = :v",
        "DELETE FROM public.kr_signal_definitions WHERE version = :v",
        "UPDATE public.kr_signal_runs SET backfilled = false WHERE id = :r",
        "DELETE FROM public.kr_signal_runs WHERE id = :r",
        "UPDATE public.kr_signal_events SET stage = 'breakout' "
        "WHERE definition_version = :v",
        "DELETE FROM public.kr_signal_events WHERE definition_version = :v",
        "TRUNCATE public.kr_signal_events",
        "TRUNCATE public.kr_signal_runs CASCADE",
        "TRUNCATE public.kr_signal_definitions CASCADE",
        "UPDATE research.coin_signal_definitions SET basis = 'specified' "
        "WHERE version = :v",
        "DELETE FROM research.coin_signal_definitions WHERE version = :v",
        "UPDATE research.coin_signal_runs SET backfilled = false WHERE id = :cr",
        "DELETE FROM research.coin_signal_runs WHERE id = :cr",
        "UPDATE research.coin_signal_events SET stage = 'breakout' "
        "WHERE definition_version = :v",
        "DELETE FROM research.coin_signal_events WHERE definition_version = :v",
        "TRUNCATE research.coin_signal_events",
        "TRUNCATE research.coin_signal_runs CASCADE",
        "TRUNCATE research.coin_signal_definitions CASCADE",
    )
    for statement in attempts:
        with pytest.raises(DBAPIError, match="insert-only") as refused:
            async with db_session.begin_nested():
                await db_session.execute(
                    text(statement),
                    {"v": version, "r": run_id, "cr": coin_run},
                )
        assert refused.value.orig.sqlstate == "23001"
    for events_table in ("public.kr_signal_events", "research.coin_signal_events"):
        remaining = (
            await db_session.execute(
                text(
                    f"SELECT count(*) FROM {events_table} WHERE definition_version = :v"
                ),
                {"v": version},
            )
        ).scalar_one()
        assert remaining == 1


@pytest.mark.asyncio
async def test_an_event_needs_a_stored_definition_version(
    db_session, coin_tables
) -> None:
    run_id, at = await _coin_run(db_session, _version())
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await store.insert_events(
                db_session,
                run_id=run_id,
                session_date=SESSION,
                first_captured_at=at,
                definition_versions=dict.fromkeys(("high52", "vol", "rs"), "v1999999"),
                events=[_coin_event()],
            )


@pytest.mark.asyncio
async def test_old_events_stay_readable_after_a_definition_change(
    db_session, signal_tables, candidate_scoring_table
) -> None:
    old, new = _version(), _version()
    await store.ensure_definitions(db_session, _definitions(old))
    await store.ensure_definitions(db_session, _definitions(new, near_pct="0.04"))
    day = date(2090, 2, 5)
    previous_basis = datetime(2090, 2, 5, 22, tzinfo=UTC)
    previous_receipt = datetime(2090, 2, 5, 21, tzinfo=UTC)
    for version, symbol in ((old, "000001"), (new, "000002")):
        run_id, at = await _seed_kr_run(
            db_session,
            session_date=day,
            definition_versions=dict.fromkeys(("high52", "vol", "rs"), version),
            backfilled=False,
            input_basis_at=previous_basis if version == old else None,
            last_good_receipt_at=previous_receipt if version == old else None,
        )
        await _seed_kr_event(
            db_session,
            run_id=run_id,
            session_date=day,
            symbol=symbol,
            definition_version=version,
            first_captured_at=at,
        )
    # By default the date's latest run decides which version is shown.
    latest = await reader.read_signals(db_session, day)
    assert [row["symbol"] for row in latest["signals"]] == ["000002"]
    assert latest["signals"][0]["definition_version"] == new
    # The older version is still readable by asking for it.
    earlier = await reader.read_signals(db_session, day, version=old)
    assert [row["symbol"] for row in earlier["signals"]] == ["000001"]
    assert earlier["counts"]["high52"]["near"] == 1
    assert earlier["run"]["run_id"] == earlier["signals"][0]["run_id"]
    assert earlier["run"]["computed_at"] == earlier["signals"][0]["first_captured_at"]
    assert earlier["run"]["input_basis_at"] == previous_basis.isoformat()
    assert earlier["run"]["last_good_receipt_at"] == previous_receipt.isoformat()
    assert earlier["run"]["definition_versions"]["high52"] == old
    assert latest["run"]["run_id"] != earlier["run"]["run_id"]
    assert latest["run"]["run_count"] == earlier["run"]["run_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gap", "expected"),
    [
        (None, ("hit", "breakout", None)),
        ("target", ("not_evaluable", None, "incomplete_session_coverage")),
        ("history", ("not_evaluable", None, "insufficient_history")),
        ("legacy_ntx_labels", ("hit", "breakout", None)),
        ("promotion", ("not_evaluable", None, "insufficient_history")),
    ],
)
async def test_minute_baseline_matches_clock_and_venue(db_session, gap, expected):
    from datetime import timedelta

    from app.core.timezone import KST
    from app.services.kr_signals.intraday import _MINUTES, volume_outcome
    from app.services.research_candles.session_coverage import BACKFILL_BATCH_LIKE

    await db_session.execute(
        text("""
        CREATE TEMP TABLE signal_minute_test (
            symbol text, venue text, session_date_kst date, time timestamptz,
            retrieved_at timestamptz, volume numeric, high numeric, close numeric,
            session_segment text, batch_id text
        ) ON COMMIT DROP
    """)
    )
    await db_session.execute(
        text("""
        CREATE TEMP TABLE signal_universe_test (
            symbol text, is_active boolean, security_type text, exchange text
        ) ON COMMIT DROP
    """)
    )
    await db_session.execute(
        text("""
        INSERT INTO signal_universe_test VALUES
            ('000001', true, 'STOCK', 'KOSPI'), ('000002', true, 'STOCK', 'KOSPI')
    """)
    )
    cutoff = datetime(2026, 11, 19, 16, 1, tzinfo=KST)
    days = [cutoff.date() - timedelta(days=n) for n in range(20, -1, -1)]
    # Each venue has its own baseline. The historic 16:01 bars would suppress
    # the KRX hit if the same-clock filter admitted the next minute.
    await db_session.execute(
        text("""
        INSERT INTO signal_minute_test
        SELECT '000001', venue, day,
               (day + bar_time) AT TIME ZONE 'Asia/Seoul',
               (day + bar_time + interval '1 minute') AT TIME ZONE 'Asia/Seoul',
               CASE WHEN bar_time = time '16:01' THEN 10000
                    WHEN day = :target THEN 90 ELSE baseline END,
               CASE WHEN day = :target THEN 101 ELSE 100 END, 100,
               CASE WHEN day = :target AND venue = 'NTX'
                         AND CAST(:gap AS text) = 'legacy_ntx_labels'
                    THEN 'NXT_POST' ELSE segment END,
               CASE WHEN day = :affected AND venue = 'KRX' AND bar_time = time '15:59'
                         AND CAST(:gap AS text) = 'promotion'
                    THEN 'promote-test' ELSE 'collector-test' END
        FROM unnest(CAST(:days AS date[])) AS dates(day)
        CROSS JOIN (VALUES ('KRX', 'KRX_REGULAR', 50),
                           ('NTX', 'NXT_OVERLAP', 200)) AS venues(venue, segment, baseline)
        CROSS JOIN (VALUES (time '15:59'), (time '16:00'), (time '16:01')) AS times(bar_time)
        WHERE NOT (day = :affected AND venue = 'KRX' AND bar_time = time '15:59'
                   AND COALESCE(CAST(:gap AS text), '') IN ('target', 'history'))
    """),
        {
            "days": days,
            "target": cutoff.date(),
            "gap": gap,
            "affected": cutoff.date() if gap == "target" else days[0],
        },
    )
    statement = text(
        _MINUTES.text.replace(
            "public.kr_candles_1m_evidence", "signal_minute_test"
        ).replace("public.kr_symbol_universe", "signal_universe_test")
    )
    expected_keys = [
        (
            datetime.combine(day, cutoff.time(), tzinfo=KST) - timedelta(minutes=ago),
            day,
            venue,
        )
        for day in days
        for venue in ("KRX", "NTX")
        for ago in (1, 2)
    ]
    times, expected_days, venues = map(list, zip(*expected_keys, strict=True))
    rows = (
        await db_session.execute(
            statement,
            {
                "days": days,
                "day": cutoff.date(),
                "start": cutoff - timedelta(days=21),
                "cutoff": cutoff,
                "observed_at": cutoff + timedelta(minutes=1),
                "expected_times": times,
                "expected_days": expected_days,
                "expected_venues": venues,
                "excluded_batches": list(BACKFILL_BATCH_LIKE),
            },
        )
    ).all()
    outcomes = {(row.symbol, row.venue): volume_outcome(row) for row in rows}
    if gap == "legacy_ntx_labels":
        ntx = next(row for row in rows if row.symbol == "000001" and row.venue == "NTX")
        assert ntx.complete
        assert ntx.time_utc == cutoff - timedelta(minutes=1)
        assert ntx.retrieved_at == cutoff
    assert outcomes == {
        ("000001", "KRX"): expected,
        ("000001", "NTX"): ("no_signal", None, None),
        ("000002", "KRX"): ("not_evaluable", None, "missing_session_bar"),
        ("000002", "NTX"): ("not_evaluable", None, "missing_session_bar"),
    }

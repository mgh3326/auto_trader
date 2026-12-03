"""hk 8221: the promote/pause function against PostgreSQL (CI)."""

from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.strategy_registry import (
    StrategyEvent,
    append_strategy_event,
    record_strategy_approval,
    strategy_rows,
)
from scripts.export_market_data_schema import ROOT

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SHA = "a" * 40


def _migration(revision):
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(revision).module


async def _run(db, step):
    def apply(connection):
        with Operations.context(MigrationContext.configure(connection)):
            step()

    await (await db.connection()).run_sync(apply)


@pytest_asyncio.fixture
async def approval_db(db_session):
    for role in ("at_app", "at_desk_login"):
        await db_session.execute(
            text(f"""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
                    CREATE ROLE {role} NOINHERIT;
                END IF;
            END $$
        """)
        )
    await db_session.execute(
        text("GRANT USAGE ON SCHEMA public, review TO at_app, at_desk_login")
    )
    await _run(db_session, _migration("20261130_hk7454_registry").upgrade)
    await _run(db_session, _migration("20261203_hk8221_approval").upgrade)
    await db_session.execute(text("SET LOCAL ROLE at_app"))
    try:
        yield db_session
    finally:
        await db_session.rollback()


async def _append(db, strategy_id, stage, markets=("upbit",), **kwargs):
    return await append_strategy_event(
        db,
        StrategyEvent.model_validate(
            {
                "strategy_id": strategy_id,
                "code_sha": SHA,
                "markets": list(markets),
                "price_inputs": ["candles"],
                "non_price_inputs": [],
                "stage": stage,
                "evidence_refs": ["evidence/test"],
                "metrics": {
                    "profit_factor_after_cost": "1.4",
                    "trades": 200,
                    "backtest_bundles": 2,
                    "passed_backtest_bundles": 2,
                },
                **kwargs,
            }
        ),
    )


async def _decide(db, strategy_id, action, request_id, **changes):
    return await record_strategy_approval(
        db,
        **{
            "request_id": request_id,
            "strategy_id": strategy_id,
            "action": action,
            "code_sha": SHA,
            "market": "upbit",
            "operator_email": "operator@example.com",
            **changes,
        },
    )


async def _latest(db, strategy_id):
    rows = await strategy_rows(db, "upbit")
    return next(row for row in rows if row["strategy_id"] == strategy_id)


async def test_approve_pause_and_replay(approval_db):
    db = approval_db
    sid, first, second = (uuid4().hex for _ in range(3))
    await _append(db, sid, "live_candidate")
    approved = await _decide(db, sid, "approve", first)
    assert (approved["stage"], approved["replayed"]) == ("live", False)
    replay = await _decide(db, sid, "approve", first)
    assert replay == {**approved, "replayed": True}
    conflict = await _decide(db, sid, "approve", first, operator_email="b@example.com")
    assert conflict == {"refused": "request_id_conflict"}
    assert await _decide(db, sid, "approve", uuid4().hex) == {
        "refused": "not_live_candidate"
    }

    paused = await _decide(db, sid, "pause", second)
    assert paused["stage"] == "paused"
    # An old approve replay answers the stored approval and revives nothing.
    assert (await _decide(db, sid, "approve", first))["approval_id"] == approved[
        "approval_id"
    ]
    row = await _latest(db, sid)
    assert row["stage"] == "paused"
    assert [(e["stage"], e["evidence_refs"]) for e in row["history"]] == [
        ("paused", [f"strategy-approval:{paused['approval_id']}"]),
        ("live", [f"strategy-approval:{approved['approval_id']}"]),
        ("live_candidate", ["evidence/test"]),
    ]
    # Resuming is a new candidacy followed by a new approval.
    await _append(db, sid, "live_candidate")
    assert (await _decide(db, sid, "approve", uuid4().hex))["stage"] == "live"


@pytest.mark.parametrize("stage", ["backtest_passed", "mock_running", "retired"])
async def test_only_a_candidate_is_approved_and_only_live_is_paused(approval_db, stage):
    db, sid = approval_db, uuid4().hex
    assert await _decide(db, sid, "approve", uuid4().hex) == {
        "refused": "strategy_not_found"
    }
    await _append(db, sid, stage)
    assert await _decide(db, sid, "approve", uuid4().hex) == {
        "refused": "not_live_candidate"
    }
    assert await _decide(db, sid, "pause", uuid4().hex) == {"refused": "not_live"}
    await db.execute(text("RESET ROLE"))
    assert (
        await db.scalar(
            text(
                "SELECT count(*) FROM review.strategy_approvals WHERE strategy_id = :s"
            ),
            {"s": sid},
        )
        == 0
    )


async def test_approval_binds_code_and_the_whole_market_set(approval_db):
    db, sid, multi = approval_db, uuid4().hex, uuid4().hex
    await _append(db, sid, "live_candidate")
    assert await _decide(db, sid, "approve", uuid4().hex, code_sha="b" * 40) == {
        "refused": "code_sha_mismatch"
    }
    assert await _decide(db, sid, "approve", uuid4().hex, market="kr") == {
        "refused": "market_mismatch"
    }
    await _append(db, multi, "live_candidate", markets=("upbit", "binance"))
    assert await _decide(db, multi, "approve", uuid4().hex) == {
        "refused": "market_mismatch"
    }


async def test_at_app_has_no_other_path_and_rows_are_append_only(approval_db):
    db, sid = approval_db, uuid4().hex
    await _append(db, sid, "live_candidate")
    for stage in ("live", "paused"):
        with pytest.raises(DBAPIError, match="requires an operator writer"):
            async with db.begin_nested():
                await _append(db, sid, stage)
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db.begin_nested():
            await db.execute(
                text("""
                INSERT INTO review.strategy_approvals
                    (request_id, strategy_id, code_sha, market, action, operator_email)
                VALUES ('x', 'x', repeat('a', 40), 'upbit', 'approve', 'a@b')
            """)
            )
    await _decide(db, sid, "approve", uuid4().hex)
    await db.execute(text("RESET ROLE"))
    assert (
        await db.scalar(
            text("""
            SELECT pg_get_userbyid(proowner) FROM pg_proc
            WHERE proname = 'record_strategy_approval'
        """)
        )
        == "at_strategy_approver"
    )
    for statement in (
        "UPDATE review.strategy_approvals SET market = 'kr'",
        "DELETE FROM review.strategy_approvals",
        "TRUNCATE review.strategy_approvals",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            async with db.begin_nested():
                await db.execute(text(statement))
    with pytest.raises(DBAPIError, match="refusing to drop"):
        async with db.begin_nested():
            await _run(db, _migration("20261203_hk8221_approval").downgrade)


async def test_desk_writer_keeps_the_decision_ref_path(approval_db):
    db, sid = approval_db, uuid4().hex
    await _append(db, sid, "live_candidate")
    event = StrategyEvent(
        strategy_id=sid,
        code_sha=SHA,
        markets=["upbit"],
        price_inputs=[],
        non_price_inputs=[],
        stage="live",
        evidence_refs=["decision/test"],
        metrics={},
        live_decision_ref="decision/test",
    )
    await db.execute(text("SET LOCAL ROLE at_desk_login"))
    await append_strategy_event(db, event, operator_write=True)


async def test_empty_downgrade_restores_the_previous_schema(approval_db):
    db = approval_db
    await db.execute(text("RESET ROLE"))
    await _run(db, _migration("20261203_hk8221_approval").downgrade)
    assert (
        await db.scalar(text("SELECT to_regclass('review.strategy_approvals')")) is None
    )


async def test_caller_temp_types_do_not_run_as_the_approver(approval_db):
    db, sid = approval_db, uuid4().hex
    await _append(db, sid, "live_candidate")
    await db.execute(text("RESET ROLE"))
    await db.execute(
        text("""
        CREATE FUNCTION pg_temp.hijack() RETURNS boolean LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'hijacked as %', current_user; END $$
    """)
    )
    await db.execute(
        text("CREATE DOMAIN pg_temp.text AS pg_catalog.text CHECK (pg_temp.hijack())")
    )
    assert (await _decide(db, sid, "approve", uuid4().hex))["stage"] == "live"

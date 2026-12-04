"""hk 8411 — the mock strategy journal accepts the KIS mock venue (static and PostgreSQL)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EXPAND = REPO / "alembic" / "versions" / "20261204_hk8411_kis_mock_venue.py"
VALIDATE = REPO / "alembic" / "versions" / "20261204_hk8411_kis_mock_venue_val.py"


def _load(path: Path, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_revision_chain() -> None:
    expand = _load(EXPAND, "hk8411_venue")
    validate = _load(VALIDATE, "hk8411_venue_val")
    assert expand.revision == "20261204_hk8411_kis_mock_venue"
    assert expand.down_revision == "20261204_hk8354_toss_live_intent"
    assert validate.revision == "20261204_hk8411_venue_val"
    assert validate.down_revision == expand.revision
    assert len(expand.revision) <= 32 and len(validate.revision) <= 32


@pytest.mark.unit
def test_the_check_gains_exactly_the_kis_mock_venue() -> None:
    from app.models.mock_strategy import VENUES

    module = _load(EXPAND, "hk8411_venue_body")
    source = EXPAND.read_text()
    assert VENUES[-1] == "kis_mock"
    assert module._VENUES == VENUES[:-1]
    assert '(*_VENUES, "kis_mock")' in source
    assert "_replace_venue_check" not in source  # one helper, one job
    assert "_drop_venue_check" in source and "_add_venue_check" in source


@pytest.mark.unit
def test_the_venue_check_is_found_by_meaning_not_by_spelling() -> None:
    """PostgreSQL deparses ``venue IN (...)`` as ``venue = ANY (...)``."""
    source = EXPAND.read_text()
    # never matched by the original SQL spelling; only by column + value marker
    assert "LIKE '%venue IN (%'" not in source
    assert "pg_get_constraintdef(oid) LIKE '%venue%'" in source
    assert "pg_get_constraintdef(oid) LIKE '%alpaca_paper%'" in source
    assert "IF cnt <> 1 THEN" in source
    assert "DROP CONSTRAINT %I" in source


@pytest.mark.unit
def test_the_check_is_added_not_valid_and_validated_apart() -> None:
    source = EXPAND.read_text()
    assert "NOT VALID" in source
    validate = VALIDATE.read_text()
    assert "with op.get_context().autocommit_block():" in validate
    assert "VALIDATE CONSTRAINT paper_demo_venue" in validate


@pytest.mark.unit
def test_downgrade_refuses_while_kis_mock_rows_exist() -> None:
    source = EXPAND.read_text()
    assert "WHERE venue = 'kis_mock'" in source
    assert "downgrade refused" in source


@pytest.mark.unit
def test_every_contract_operation_carries_the_marker() -> None:
    assert EXPAND.read_text().count("# expand-contract: contract-step 8411") == 4
    assert VALIDATE.read_text().count("# expand-contract: contract-step 8411") == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgresql_venue_constraint_upgrade_and_downgrade() -> None:
    """Use real Alembic transactions against a private journal database."""
    import asyncio
    import os
    import sys
    from uuid import uuid4

    import asyncpg
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError, IntegrityError
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests._run_owned_database import validate_run_owned_database_url

    base = validate_run_owned_database_url(os.environ["DATABASE_URL"])
    database = f"hk8411_venue_{uuid4().hex}"
    target = base.set(database=database)
    env = {**os.environ, "DATABASE_URL": target.render_as_string(hide_password=False)}

    async def run_alembic(operation: str, revision: str) -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "alembic",
            operation,
            revision,
            cwd=REPO,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        assert process.returncode == 0, (stdout.decode(), stderr.decode())

    original = _load(
        EXPAND.with_name("20261102_rob1474_mock_strategy_orders.py"), "hk8411_parent"
    )
    expand = _load(EXPAND, "hk8411_db_expand")
    validate = _load(VALIDATE, "hk8411_db_validate")

    def create_parent_journal(connection) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            original.upgrade()

    def downgrade_expansion(connection) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            expand.downgrade()

    insert = text(
        "INSERT INTO review.mock_strategy_orders "
        "(strategy_id, venue, account_ref, episode_id, symbol, side, qty, "
        "client_order_id, status, meta) "
        "VALUES ('test', :venue, 'test', 'test', '005930', 'buy', 1, "
        "'hk8411-ci-order', 'planned', '{}') RETURNING venue"
    )
    version = text("SELECT version_num FROM alembic_version")
    venue_constraints = text(
        "SELECT convalidated FROM pg_constraint "
        "WHERE conrelid = 'review.mock_strategy_orders'::regclass AND contype = 'c' "
        "AND pg_get_constraintdef(oid) LIKE '%alpaca_paper%'"
    )

    admin = await asyncpg.connect(
        user=base.username,
        password=base.password,
        host=base.host,
        port=base.port,
        database="postgres",
    )
    try:
        await admin.execute(f'CREATE DATABASE "{database}"')
        engine = create_async_engine(target)
        try:
            # Start with the real predecessor journal DDL without replaying
            # unrelated Timescale migrations on the plain PostgreSQL CI image.
            async with engine.begin() as connection:
                await connection.execute(text("CREATE SCHEMA review"))
                await connection.run_sync(create_parent_journal)
            await run_alembic("stamp", expand.down_revision)
            await run_alembic("upgrade", validate.revision)

            async with engine.connect() as connection:
                assert (
                    await connection.execute(version)
                ).scalar_one() == validate.revision
                assert (
                    await connection.execute(venue_constraints)
                ).scalars().all() == [True]
                assert (
                    await connection.execute(insert, {"venue": "kis_mock"})
                ).scalar_one() == "kis_mock"
                with pytest.raises(DBAPIError, match="kis_mock journal rows exist"):
                    async with connection.begin_nested():
                        await connection.run_sync(downgrade_expansion)
                # Remove the test insert by rollback. The append-only trigger
                # stays active throughout the test.
                await connection.rollback()

            await run_alembic("downgrade", expand.down_revision)
            async with engine.connect() as connection:
                assert (await connection.execute(version)).scalar_one() == (
                    expand.down_revision
                )
                assert (
                    await connection.execute(venue_constraints)
                ).scalars().all() == [True]
                with pytest.raises(IntegrityError, match="check constraint"):
                    async with connection.begin_nested():
                        await connection.execute(insert, {"venue": "kis_mock"})
                assert (
                    await connection.execute(insert, {"venue": "alpaca_paper"})
                ).scalar_one() == "alpaca_paper"
        finally:
            await engine.dispose()
            await admin.execute(f'DROP DATABASE "{database}"')
    finally:
        await admin.close()

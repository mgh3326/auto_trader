"""hk 7788 verification scans against a database where the Factortrail roles exist (CI only).

Stock PostgreSQL grants UPDATE on pg_catalog.pg_settings to PUBLIC. An unscoped
pg_class scan therefore rejects every database once the login role exists. These
tests run the rendered scan queries directly, because the full migration's role
guard reads pg_auth_members.inherit_option, which needs PostgreSQL 16 and the CI
job runs 15. Every change is rolled back.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from alembic.script import ScriptDirectory
from sqlalchemy import text

from scripts.export_market_data_schema import ROOT, offline_sql

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

REVISION = "20261201_hk7788_ft_reader"
WRITE_SCAN = "Factortrail reader or login has an effective table write privilege"
SCAN_MESSAGES = (
    WRITE_SCAN,
    "Factortrail reader or login has SELECT outside the approved table list",
    "Factortrail reader or login has sequence privileges",
    "Factortrail reader or login has USAGE outside approved schemas",
    "Factortrail reader or login has schema CREATE",
)
BLOCK = re.compile(
    r"IF EXISTS \((?P<query>.*?)\)\s*THEN\s*RAISE EXCEPTION '(?P<message>[^']*)';",
    re.DOTALL,
)
CREATE_ROLES = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
    ) THEN
        CREATE ROLE at_factortrail_reader NOLOGIN NOINHERIT;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'factortrail_board_login'
    ) THEN
        CREATE ROLE factortrail_board_login LOGIN INHERIT;
    END IF;
END $$
"""


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _scans() -> dict[str, str]:
    """Rendered verification queries as boolean expressions, keyed by message."""
    sql = offline_sql(_migration())
    scans: dict[str, str] = {}
    for match in BLOCK.finditer(sql):
        if match["message"] not in SCAN_MESSAGES:
            continue
        parts = match["query"].split(") OR EXISTS (")
        scans[match["message"]] = " OR ".join(f"EXISTS ({part})" for part in parts)
    return scans


@pytest_asyncio.fixture
async def connection():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as conn:
        try:
            await conn.execute(text(CREATE_ROLES))
            yield conn
        finally:
            await conn.rollback()


async def test_every_rendered_scan_is_present_and_runs(connection) -> None:
    scans = _scans()

    assert set(scans) == set(SCAN_MESSAGES)
    for message, expression in scans.items():
        result = await connection.execute(text(f"SELECT ({expression})"))
        assert result.scalar() is False, message


async def test_the_write_scan_ignores_the_catalog_trap(connection) -> None:
    trap = await connection.execute(
        text("SELECT has_table_privilege('public', 'pg_catalog.pg_settings', 'UPDATE')")
    )
    assert trap.scalar() is True

    scans = _scans()
    unscoped = scans[WRITE_SCAN].replace(_migration().SYSTEM_SCHEMA_SCOPE, "TRUE")
    assert unscoped != scans[WRITE_SCAN]

    # The unscoped form reproduces the production failure on this database.
    assert (await connection.execute(text(f"SELECT ({unscoped})"))).scalar() is True
    assert (
        await connection.execute(text(f"SELECT ({scans[WRITE_SCAN]})"))
    ).scalar() is False

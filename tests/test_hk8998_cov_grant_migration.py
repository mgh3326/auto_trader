"""hk 8998: the market-data writer may record Upbit minute collection coverage.

Offline shape only: the grant set, the role condition, the warning, and the
downgrade. The PostgreSQL round trip is CI's.
"""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk8998_cov_grant"
PREVIOUS = "20261214_hk8723_retire_bridge"
ROLE = "at_marketdata_writer"
TABLE = "public.upbit_minute_collection_coverage"
PRIVILEGES = "SELECT, INSERT"
GRANT = f"GRANT {PRIVILEGES} ON TABLE {TABLE} TO {ROLE};"
REVOKE = f"REVOKE {PRIVILEGES} ON TABLE {TABLE} FROM {ROLE};"


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def test_revision_chains_after_the_current_head() -> None:
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION


def test_the_revision_is_in_the_single_alembic_line() -> None:
    # Later migrations may extend the chain; it must stay one line through this one.
    directory = ScriptDirectory(str(ROOT / "alembic"))
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_upgrade_grants_select_and_insert_on_the_coverage_table() -> None:
    upgrade = offline_sql(_migration())

    assert upgrade.count(GRANT) == 1
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))
    assert grants == {f"{PRIVILEGES} ON TABLE {TABLE}"}
    assert "GRANT USAGE" not in upgrade
    assert "ON SCHEMA" not in upgrade
    assert "SEQUENCE" not in upgrade


def test_downgrade_revokes_exactly_the_same_grant() -> None:
    migration = _migration()
    downgrade = offline_sql_downgrade(migration)

    assert downgrade.count(REVOKE) == 1
    revokes = set(re.findall(rf"REVOKE (.+?) FROM {ROLE};", downgrade))
    assert revokes == {f"{PRIVILEGES} ON TABLE {TABLE}"}
    assert "RAISE WARNING" not in downgrade


def test_grants_are_conditional_on_the_role_and_warn_when_absent() -> None:
    upgrade = offline_sql(_migration())

    role_guard = f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'"
    assert role_guard in upgrade
    assert upgrade.index(role_guard) < upgrade.index(GRANT)
    assert f"RAISE WARNING 'Market-data grants skipped: {ROLE} is absent'" in upgrade


def test_source_has_no_role_creation_or_other_grants() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")

    assert "CREATE ROLE" not in source
    assert "ALTER DEFAULT PRIVILEGES" not in source
    assert "ON SCHEMA" not in source
    assert "SEQUENCE" not in source
    assert "ALL TABLES" not in source


def test_revision_id_fits_the_alembic_version_column() -> None:
    # alembic_version.version_num is VARCHAR(32); a longer id fails at the stamp.
    assert len(REVISION) <= 32
    assert _migration().revision == REVISION

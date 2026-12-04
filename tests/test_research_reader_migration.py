"""Static ACL contract for hk 8374's research reader role."""

import re
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261204_hk8374_rr"
ROLE = "at_research_reader"
SCHEMAS = "public, research, review"


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def test_migration_chains_from_current_head_and_is_the_only_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == "20261204_hk8274_final_fill"
    assert directory.get_heads() == [REVISION]


def test_upgrade_renders_only_select_and_schema_usage_grants(monkeypatch) -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)
    upgrade_flat = re.sub(r"\s+", " ", upgrade)
    downgrade_flat = re.sub(r"\s+", " ", downgrade)

    assert f"CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB" in upgrade
    assert f"GRANT USAGE ON SCHEMA {SCHEMAS} TO {ROLE};" in upgrade
    assert f"GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMAS} TO {ROLE};" in upgrade
    assert (
        f"ALTER DEFAULT PRIVILEGES FOR ROLE at_migration_owner IN SCHEMA {SCHEMAS} "
        f"GRANT SELECT ON TABLES TO {ROLE};"
    ) in upgrade_flat
    assert "cannot create at_research_reader" in upgrade
    assert "rolname = current_user AND (rolsuper OR rolcreaterole)" in upgrade
    assert "RAISE WARNING 'Research reader grants skipped" in upgrade
    assert "RETURN;" in upgrade
    assert "at_research_reader must not inherit another role" in upgrade

    forbidden = re.compile(
        r"\b(?:INSERT|UPDATE|DELETE|TRUNCATE|EXECUTE|USAGE\s+ON\s+SEQUENCE|"
        r"ALL\s+ON\s+(?:TABLES|SEQUENCES|FUNCTIONS))\b",
        re.IGNORECASE,
    )
    assert not forbidden.search(upgrade)
    assert f"REVOKE SELECT ON ALL TABLES IN SCHEMA {SCHEMAS} FROM {ROLE};" in downgrade_flat
    assert f"REVOKE USAGE ON SCHEMA {SCHEMAS} FROM {ROLE};" in downgrade_flat
    assert f"DROP ROLE {ROLE};" in downgrade_flat


def test_downgrade_refuses_while_a_login_is_a_member() -> None:
    migration = _migration()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)
    assert "AND member.rolcanlogin" in downgrade
    assert f"Cannot drop {ROLE}: a login role is a member" in downgrade
    assert f"DROP ROLE {ROLE};" in downgrade


def test_future_table_privileges_are_conditional_on_owner_role() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")
    assert "OWNER_ROLE = \"at_migration_owner\"" in source
    assert "rolname = '{OWNER_ROLE}'" in source
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER_ROLE}" in source

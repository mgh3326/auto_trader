"""Static ACL contract for hk 8374's research reader role."""

import re

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261204_hk8374_rr"
ROLE = "at_research_reader"
SCHEMAS = ("public", "research", "review")


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def test_migration_chains_from_current_head_and_is_the_only_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == "20261204_hk8274_final_fill"
    assert directory.get_heads() == [REVISION]


def test_upgrade_renders_only_the_approved_select_and_schema_usage_grants(
    monkeypatch,
) -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)
    upgrade_flat = re.sub(r"\s+", " ", upgrade)
    downgrade_flat = re.sub(r"\s+", " ", downgrade)

    assert f"CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB" in upgrade
    assert "cannot create at_research_reader" in upgrade
    assert "rolname = current_user AND (rolsuper OR rolcreaterole)" in upgrade
    assert "RAISE WARNING 'Research reader grants skipped" in upgrade
    assert "Research reader grants skipped: research_reader_login is absent" in upgrade
    assert "RETURN;" in upgrade
    assert "at_research_reader must not inherit another role" in upgrade
    assert "login.rolname <> 'research_reader_login'" in upgrade_flat
    assert "pg_catalog.pg_has_role(login.oid, reader.oid, 'USAGE')" in upgrade_flat
    assert "pg_catalog.pg_has_role(login.oid, reader.oid, 'SET')" in upgrade_flat
    assert "membership.inherit_option OR membership.set_option" in upgrade_flat
    assert "Another role already holds research_reader_login privileges" in upgrade
    assert "parent.oid <> login.oid" in upgrade_flat
    assert "parent.oid <> reader.oid" in upgrade_flat
    assert "pg_catalog.pg_has_role(login.oid, parent.oid, 'USAGE')" in upgrade_flat
    assert "pg_catalog.pg_has_role(login.oid, parent.oid, 'SET')" in upgrade_flat
    assert (
        "research_reader_login must not inherit or SET any role outside at_research_reader"
        in upgrade
    )
    assert "pg_catalog.aclexplode(c.relacl)" in upgrade
    assert "pg_catalog.aclexplode(a.attacl)" in upgrade
    assert "pg_catalog.aclexplode(p.proacl)" in upgrade
    assert "pg_catalog.aclexplode(d.defaclacl)" in upgrade
    assert "c.relkind IN ('r', 'p', 'v', 'm', 'f')" in upgrade
    assert "acl.privilege_type = 'SELECT'" in upgrade
    assert "NOT acl.is_grantable" in upgrade
    assert "FROM pg_catalog.pg_shdepend dependency" in upgrade
    assert "dependency.deptype = 'o'" in upgrade
    assert "at_research_reader must not own database objects" in upgrade
    assert "has pre-existing ACLs outside the approved read-only set" in upgrade
    assert upgrade_flat.index("has pre-existing ACLs outside") < upgrade_flat.index(
        "GRANT USAGE ON SCHEMA"
    )
    assert upgrade_flat.index("must not own database objects") < upgrade_flat.index(
        "GRANT USAGE ON SCHEMA"
    )
    assert upgrade_flat.index(
        "research_reader_login must not inherit or SET any role outside at_research_reader"
    ) < upgrade_flat.index("GRANT USAGE ON SCHEMA")
    assert upgrade_flat.index(
        "Unexpected login role already holds"
    ) < upgrade_flat.index("GRANT USAGE ON SCHEMA")
    assert "SELECT WITH GRANT OPTION" in upgrade
    assert "owner.rolname = 'nhplug_security_owner'" in upgrade
    assert "no grant option" in upgrade
    assert "ALTER DEFAULT PRIVILEGES" not in upgrade
    assert "ON ALL TABLES" not in upgrade

    expected_grants = {f"USAGE ON SCHEMA {schema}" for schema in SCHEMAS} | {
        f"SELECT ON TABLE {table}" for table in migration.TABLES
    }
    grant_clauses = set(
        re.findall(
            rf"^\s*GRANT\s+(.+?)\s+TO\s+{ROLE}\s*;",
            upgrade,
            re.MULTILINE | re.DOTALL,
        )
    )
    assert grant_clauses == expected_grants

    forbidden = re.compile(
        r"\b(?:INSERT|UPDATE|DELETE|TRUNCATE|EXECUTE|"
        r"USAGE\s+ON\s+(?:ALL\s+)?SEQUENCES?|"
        r"ALL(?:\s+PRIVILEGES)?\s+ON\s+(?:ALL\s+)?"
        r"(?:TABLES|SEQUENCES|FUNCTIONS)|SELECT\s+ON\s+SEQUENCE|"
        r"SELECT\s+ON\s+ALL\s+SEQUENCES)\b",
        re.IGNORECASE,
    )
    assert not forbidden.search(upgrade)
    assert forbidden.search(
        "GRANT ALL ON ALL TABLES IN SCHEMA public TO at_research_reader;"
    )
    assert forbidden.search(
        "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO at_research_reader;"
    )
    revoke_clauses = set(
        re.findall(
            rf"^\s*REVOKE\s+(.+?)\s+FROM\s+{ROLE}\s*;",
            downgrade,
            re.MULTILINE | re.DOTALL,
        )
    )
    expected_revokes = {f"SELECT ON TABLE {table}" for table in migration.TABLES} | {
        f"USAGE ON SCHEMA {schema}" for schema in SCHEMAS
    }
    assert revoke_clauses == expected_revokes
    assert f"DROP ROLE {ROLE};" in downgrade_flat


def test_downgrade_refuses_while_a_login_is_a_member() -> None:
    migration = _migration()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)
    assert "pg_catalog.pg_has_role(login.oid, reader.oid, 'USAGE')" in downgrade
    assert "pg_catalog.pg_has_role(login.oid, reader.oid, 'SET')" in downgrade
    assert "NOT login.rolsuper" in downgrade
    assert "'MEMBER'" not in downgrade
    assert f"Cannot downgrade {ROLE}: a login role holds reader privileges" in downgrade
    assert f"DROP ROLE {ROLE};" in downgrade
    assert f"DBA must drop {ROLE}" in downgrade


def test_allowlist_excludes_sensitive_and_nhplug_security_owned_relations() -> None:
    migration = _migration()
    assert set(migration.PUBLIC_TABLES) == {
        "crypto_candles_1d",
        "crypto_candles_1d_revisions",
        "crypto_candles_1m",
        "crypto_instruments",
        "invest_momentum_event_runs",
        "invest_momentum_event_snapshots",
        "invest_screener_snapshots",
        "investor_flow_snapshots",
        "kr_candles_1d",
        "kr_candles_1d_revisions",
        "kr_candles_1m",
        "kr_symbol_universe",
        "krx_official_daily",
        "level_plan_batches",
        "level_plans",
        "market_event_ingestion_partitions",
        "market_event_revisions",
        "market_event_sources",
        "market_event_values",
        "market_events",
        "market_valuation_snapshots",
        "news_articles",
        "research_reports",
        "symbol_news_relevance",
        "symbol_sectors",
        "upbit_symbol_universe",
        "us_candles_1d",
        "us_candles_1d_revisions",
        "us_candles_1m",
        "us_symbol_universe",
    }
    assert set(migration.REVIEW_TABLES) == {
        "account_value_snapshots",
        "candidate_scoring_attempts",
        "candidate_scoring_holdings",
        "candidate_scoring_runs",
    }
    assert not {"users", "telegram_callback_inbox", "nhplug_mock_key_version"} & {
        table.rsplit(".", 1)[-1] for table in migration.TABLES
    }

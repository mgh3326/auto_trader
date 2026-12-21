"""hk 9590 reader grants remain explicit, read-only and reversible."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9590_reader_grants"
PREVIOUS = "20261221_hk8989_draft_source_val"
FACTORTRAIL_ROLE = "at_factortrail_reader"
FACTORTRAIL_LOGIN = "factortrail_board_login"
FACTORTRAIL_TABLES = {
    "public.kr_swing_entries",
    "public.kr_swing_sessions",
    "public.level_plan_batches",
    "public.level_plans",
    "public.operator_watchlist_history",
    "public.strategy_stage_events",
    "review.candidate_scoring_attempts",
    "review.strategy_approvals",
}
FILLWIRE_ROLE = "at_marketdata_writer"
FILLWIRE_LOGIN = "fillwire_marketdata_login"
FILLWIRE_TABLES = {
    "public.level_plan_batches",
    "public.level_plans",
    "public.operator_watchlist_history",
    "public.strategy_stage_events",
    "review.strategy_approvals",
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def _grants(sql: str, role: str) -> set[str]:
    return set(re.findall(rf"GRANT (.+?) TO {role};", sql))


def _revokes(sql: str, role: str) -> set[str]:
    return set(re.findall(rf"REVOKE (.+?) FROM {role};", sql))


def test_revision_chains_after_current_head_and_keeps_single_line() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)

    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_shape_test_is_assigned_to_exactly_one_ci_shard() -> None:
    test_file = "tests/test_hk9590_reader_grants_migration.py"
    manifests = sorted((ROOT / "ci_shards").glob("shard-*.txt"))
    assignments = [
        manifest.name
        for manifest in manifests
        if test_file in manifest.read_text(encoding="utf-8").splitlines()
    ]

    assert len(assignments) == 1


def test_upgrade_grants_select_only_to_each_roles_exact_tables() -> None:
    upgrade = offline_sql(_migration())

    assert _grants(upgrade, FACTORTRAIL_ROLE) == {
        f"SELECT ON TABLE {table}" for table in FACTORTRAIL_TABLES
    }
    assert _grants(upgrade, FILLWIRE_ROLE) == {
        f"SELECT ON TABLE {table}" for table in FILLWIRE_TABLES
    }
    assert len(FACTORTRAIL_TABLES) == 8
    assert len(FILLWIRE_TABLES) == 5


def test_downgrade_revokes_exactly_each_roles_grants() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    assert _revokes(downgrade, FACTORTRAIL_ROLE) == _grants(upgrade, FACTORTRAIL_ROLE)
    assert _revokes(downgrade, FILLWIRE_ROLE) == _grants(upgrade, FILLWIRE_ROLE)


def test_each_group_and_login_must_exist_before_grants() -> None:
    upgrade = offline_sql(_migration())

    for role, login, label in (
        (FACTORTRAIL_ROLE, FACTORTRAIL_LOGIN, "Factortrail"),
        (FILLWIRE_ROLE, FILLWIRE_LOGIN, "Fillwire"),
    ):
        assert f"WHERE rolname = '{role}'" in upgrade
        assert f"WHERE rolname = '{login}'" in upgrade
        assert f"{label} reader grants skipped: group or login is absent" in upgrade


def test_every_relation_is_checked_in_migration_history() -> None:
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "alembic" / "versions").glob("*.py")
        if path.name != "20261221_hk9590_reader_grants.py"
    )

    for table in FACTORTRAIL_TABLES | FILLWIRE_TABLES:
        schema, name = table.split(".")
        assert re.search(rf"{schema}\.{name}|\"{name}\"", source), table
    assert "review.strategy_stage_events" not in source


def test_source_has_no_write_sequence_schema_or_future_table_grants() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")

    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|USAGE)\b",
        source,
    )
    assert "ALL TABLES IN SCHEMA" not in source
    assert "SEQUENCE" not in source
    assert "ON SCHEMA" not in source

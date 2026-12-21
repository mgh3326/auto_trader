"""hk 9610: keep retro mock reader grants explicit and reversible."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9610_mock_grants"
PREVIOUS = "20261221_hk9607_notice_grants"
ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLES = {
    "review.mock_strategy_orders",
    "review.zone_ladder_mock_candidates",
    "public.krx_official_daily_market_completions",
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _offline_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def test_revision_follows_current_head_and_keeps_one_line() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)

    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    assert len(REVISION) <= 32
    assert len(directory.get_heads()) == 1
    assert REVISION in {
        step.revision
        for step in directory.iterate_revisions(directory.get_heads()[0], None)
    }


def test_shape_test_is_assigned_to_exactly_one_ci_shard() -> None:
    test_file = "tests/test_hk9610_mock_reader_grants_migration.py"
    manifests = sorted((ROOT / "ci_shards").glob("shard-*.txt"))
    assignments = [
        manifest.name
        for manifest in manifests
        if test_file in manifest.read_text(encoding="utf-8").splitlines()
    ]

    assert len(assignments) == 1


def test_upgrade_grants_select_only_on_the_three_explicit_tables() -> None:
    upgrade = offline_sql(_migration())
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))

    assert grants == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert len(grants) == 3
    for forbidden in (
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "GRANT ALL",
        "INSERT",
        "UPDATE",
        "DELETE",
        "SEQUENCE",
        "ON SCHEMA",
    ):
        assert forbidden not in upgrade


def test_downgrade_revokes_exactly_the_three_grants() -> None:
    downgrade = _offline_downgrade(_migration())
    revokes = set(re.findall(rf"REVOKE (.+?) FROM {ROLE};", downgrade))

    assert revokes == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert not re.search(r"\bGRANT\b", downgrade)


def test_each_group_and_login_must_exist_before_grants() -> None:
    upgrade = offline_sql(_migration())

    for role in (ROLE, LOGIN_ROLE):
        assert f"WHERE rolname = '{role}'" in upgrade
    assert (
        "RAISE WARNING 'Factortrail reader grants skipped: group or login is absent';"
        in upgrade
    )
    for table in TABLES:
        assert f"pg_catalog.to_regclass('{table}')" in upgrade
        assert (
            f"RAISE EXCEPTION 'Missing Factortrail reader object {table}';" in upgrade
        )


def test_missing_role_recovery_restores_schema_usage_before_hk9610_tables() -> None:
    contract = Path(
        "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")
    runbook = Path("docs/runbooks/factortrail-postgres-reader.md").read_text(
        encoding="utf-8"
    )
    hk7788_render = "20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader"
    hk9610_render = "20261221_hk9607_notice_grants:20261221_hk9610_mock_grants"

    for document in (contract, runbook):
        assert document.index(hk7788_render) < document.index(hk9610_render)
        assert "has_schema_privilege(session_user, 'review', 'USAGE')" in document
        for table in TABLES:
            assert table in document

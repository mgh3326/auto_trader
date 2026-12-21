"""Contract tests for Fillwire crypto notice revision grants (hk 9607)."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9607_notice_grants"
PREVIOUS = "20261221_hk9590_reader_grants"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
EVENTS_TABLE = "public.market_events"
REVISIONS_TABLE = "public.market_event_revisions"
SEQUENCE = "public.market_event_revisions_id_seq"
UPDATE_COLUMN_ORDER = (
    "title",
    "event_date",
    "symbol",
    "release_time_utc",
    "release_time_local",
    "source_timezone",
    "time_hint",
    "status",
    "source_url",
    "raw_payload_json",
    "fetched_at",
    "provider_created_at",
    "provider_created_raw",
    "provider_updated_at",
    "provider_updated_raw",
    "updated_at",
)
UPDATE_COLUMNS = set(UPDATE_COLUMN_ORDER)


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


def _grants(sql: str) -> set[str]:
    return set(re.findall(rf"GRANT (.+?) TO {WRITER};", sql))


def _revokes(sql: str) -> set[str]:
    return set(re.findall(rf"REVOKE (.+?) FROM {WRITER};", sql))


def test_revision_chains_after_hk9590_and_keeps_single_line() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)

    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    assert len(REVISION) <= 32
    assert len(directory.get_heads()) == 1
    assert REVISION in {
        item.revision for item in directory.iterate_revisions(REVISION, None)
    }


def test_grants_are_exact_and_downgrade_revokes_them() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    assert _grants(upgrade) == {
        f"SELECT, INSERT ON TABLE {REVISIONS_TABLE}",
        f"UPDATE ({', '.join(UPDATE_COLUMN_ORDER)}) ON TABLE {EVENTS_TABLE}",
        f"USAGE ON SEQUENCE {SEQUENCE}",
    }
    assert _revokes(downgrade) == _grants(upgrade)
    assert "UPDATE ON TABLE public.market_events" not in upgrade
    assert "DELETE" not in upgrade


def test_grants_require_both_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert (
        "Market-data grants skipped: crypto notice group or login is absent" in upgrade
    )


def test_writer_update_guard_limits_row_scope_to_upbit_and_bithumb_notices() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    assert "CREATE TRIGGER trg_market_events_writer_notice_source_guard" in upgrade
    assert "pg_catalog.pg_has_role(current_user, oid, 'member')" in upgrade
    assert "OLD.source NOT IN ('upbit_notice', 'bithumb_notice')" in upgrade
    assert "NEW.source IS DISTINCT FROM OLD.source" in upgrade
    assert "at_marketdata_writer may update only crypto notice rows" in upgrade
    assert (
        "DROP TRIGGER IF EXISTS trg_market_events_writer_notice_source_guard"
        in downgrade
    )
    assert (
        "DROP FUNCTION IF EXISTS public.reject_non_notice_market_event_update()"
        in downgrade
    )


def test_revision_table_stays_append_only_and_uses_its_real_sequence() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")
    upgrade = offline_sql(_migration())

    assert f"SELECT, INSERT ON TABLE {REVISIONS_TABLE}" in upgrade
    assert f"USAGE ON SEQUENCE {SEQUENCE}" in upgrade
    assert not re.search(r"GRANT\s+UPDATE|GRANT\s+DELETE", source)
    assert "first_received_at" not in source


def test_all_updated_columns_exist_on_the_model_and_shape_test_is_sharded() -> None:
    from app.models.market_events import MarketEvent

    assert UPDATE_COLUMNS <= set(MarketEvent.__table__.columns.keys())
    test_file = "tests/test_hk9607_notice_revision_grants_migration.py"
    manifests = sorted((ROOT / "ci_shards").glob("shard-*.txt"))
    assignments = [
        manifest.name
        for manifest in manifests
        if test_file in manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1

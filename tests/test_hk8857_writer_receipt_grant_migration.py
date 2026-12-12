"""hk 8857: the market-data writer may UPDATE the receipt-upgrade columns of the minute bases.

Offline shape only: the grant set, the role condition, the warning, and the
downgrade. The PostgreSQL round trip and the ON CONFLICT upgrade are CI's.
"""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk8857_writer_rcpt"
PREVIOUS = "20261213_hk8847_ft_market_grants"
ROLE = "at_marketdata_writer"
RECEIPT_COLUMNS = (
    "session_segment",
    "source",
    "retrieved_at",
    "batch_id",
    "receipt_ohlcv",
)
EXPECTED = {
    "public.kr_candles_1m": ("session_date_kst", *RECEIPT_COLUMNS),
    "public.us_candles_1m": ("session_date", *RECEIPT_COLUMNS),
}
GRANT_PATTERN = re.compile(rf"GRANT UPDATE \(([^)]*)\) ON TABLE (\S+) TO {ROLE};")
REVOKE_PATTERN = re.compile(rf"REVOKE UPDATE \(([^)]*)\) ON TABLE (\S+) FROM {ROLE};")


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def _columns(sql: str, pattern: re.Pattern) -> dict[str, tuple[str, ...]]:
    found = {}
    for columns, table in pattern.findall(sql):
        found[table] = tuple(part.strip() for part in columns.split(","))
    return found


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


def test_upgrade_grants_update_on_exactly_the_receipt_columns_per_table() -> None:
    upgrade = offline_sql(_migration())

    granted = _columns(upgrade, GRANT_PATTERN)
    assert granted == EXPECTED
    assert len(granted) == 2
    # One GRANT statement per table, nothing table-wide.
    assert upgrade.count("GRANT UPDATE (") == 2


def test_upgrade_grants_no_other_privilege_to_the_writer() -> None:
    upgrade = offline_sql(_migration())

    assert f"TO {ROLE};" in upgrade
    assert not re.search(rf"GRANT (?!UPDATE \()[^;]*TO {ROLE}", upgrade)
    assert "GRANT USAGE" not in upgrade
    assert "GRANT SELECT" not in upgrade
    assert "GRANT INSERT" not in upgrade
    assert "GRANT DELETE" not in upgrade
    assert "GRANT TRUNCATE" not in upgrade


def test_downgrade_revokes_exactly_the_same_column_grants() -> None:
    migration = _migration()
    revoked = _columns(offline_sql_downgrade(migration), REVOKE_PATTERN)
    granted = _columns(offline_sql(migration), GRANT_PATTERN)
    assert revoked == granted == EXPECTED


def test_grants_are_conditional_on_the_group_and_warn_when_absent() -> None:
    upgrade = offline_sql(_migration())

    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in upgrade
    assert f"RAISE WARNING 'Market-data grants skipped: {ROLE} is absent'" in upgrade
    assert "current_user = 'at_migration_owner' AND true" in upgrade
    assert "RAISE EXCEPTION 'Missing operational minute table" in upgrade


def test_downgrade_is_conditional_and_quiet_when_the_group_is_absent() -> None:
    downgrade = offline_sql_downgrade(_migration())

    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in downgrade
    assert "RAISE WARNING" not in downgrade
    # The table-missing guard is inert on downgrade (AND false); it never raises.
    assert "current_user = 'at_migration_owner' AND false" in downgrade


def test_source_has_no_table_wide_update_or_write_grants() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")

    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|DELETE|TRUNCATE|REFERENCES|TRIGGER|USAGE|SELECT)\b",
        source,
    )
    assert not re.search(r"GRANT\s+UPDATE\s+ON\s+TABLE", source)
    assert "ALL TABLES IN SCHEMA" not in source
    assert "SEQUENCE" not in source
    assert "ON SCHEMA" not in source
    assert "CREATE TRIGGER" not in source
    assert "CREATE FUNCTION" not in source


def test_revision_id_fits_the_alembic_version_column() -> None:
    # alembic_version.version_num is VARCHAR(32); a longer id fails at the stamp.
    assert len(REVISION) <= 32
    assert _migration().revision == REVISION

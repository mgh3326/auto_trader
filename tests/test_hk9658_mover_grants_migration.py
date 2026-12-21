"""Offline contract for Fillwire intraday mover writer grants (hk 9658)."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9658_mover_grants"
PREVIOUS = "20261222_hk9652_breadth_lookup"
WRITER = "at_marketdata_writer"
SELECT_COLUMNS = {
    "public.invest_momentum_event_snapshots": (
        "surface",
        "snapshot_at",
        "trade_type",
        "market_type",
        "order_type",
    ),
    "public.invest_momentum_event_runs": ("run_id", "surface"),
}
INSERT_COLUMNS = {
    "public.invest_momentum_event_snapshots": (
        "snapshot_at",
        "trading_date",
        "source",
        "surface",
        "market",
        "trade_type",
        "market_type",
        "order_type",
        "rank",
        "symbol",
        "name",
        "price",
        "change_amount",
        "change_rate",
        "volume",
        "trade_value",
        "market_cap",
        "asset_type",
        "first_received_at",
        "field_reasons",
        "raw_payload",
    ),
    "public.invest_momentum_event_runs": (
        "run_id",
        "snapshot_at",
        "trading_date",
        "surface",
        "status",
        "reason",
        "row_count",
    ),
}
SEQUENCES = (
    "public.invest_momentum_event_snapshots_id_seq",
    "public.invest_momentum_event_runs_id_seq",
)


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def _privileges(sql: str, verb: str) -> list[str]:
    direction = "TO" if verb == "GRANT" else "FROM"
    return re.findall(rf"{verb} (.+?) {direction} {WRITER};", sql)


def test_single_head_and_ci_shard() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    head = directory.get_current_head()
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
    assert directory.get_revision(REVISION).down_revision == PREVIOUS
    assert len(REVISION) <= 32
    assignments = [
        path
        for path in (ROOT / "ci_shards").glob("shard-*.txt")
        if "tests/test_hk9658_mover_grants_migration.py"
        in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_upgrade_grants_exact_insert_columns_and_identity_sequences() -> None:
    upgrade = offline_sql(_migration())
    expected_selects = [
        f"SELECT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in SELECT_COLUMNS.items()
    ]
    expected_inserts_and_sequences = [
        f"INSERT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in INSERT_COLUMNS.items()
    ] + [f"USAGE ON SEQUENCE {sequence}" for sequence in SEQUENCES]
    grants = _privileges(upgrade, "GRANT")
    assert grants[: len(expected_selects)] == expected_selects
    assert grants[len(expected_selects) :] == expected_inserts_and_sequences
    assert not re.search(r"GRANT (?:UPDATE|DELETE|TRUNCATE)\b", upgrade)
    assert not re.search(r"GRANT SELECT ON TABLE", upgrade)


def test_downgrade_revokes_exactly_the_upgrade_grants() -> None:
    migration = _migration()

    class Downgrade:
        upgrade = staticmethod(migration.downgrade)

    downgrade = offline_sql(Downgrade)
    assert _privileges(downgrade, "REVOKE") == _privileges(
        offline_sql(migration), "GRANT"
    )
    assert not _privileges(downgrade, "GRANT")


def test_grants_are_conditional_on_writer_roles_and_tables() -> None:
    upgrade = offline_sql(_migration())
    assert "rolname = 'at_marketdata_writer'" in upgrade
    assert "rolname = 'fillwire_marketdata_login'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    for table in (*INSERT_COLUMNS, *SEQUENCES):
        assert f"pg_catalog.to_regclass('{table}') IS NOT NULL THEN" in upgrade
    assert "ELSIF current_user = 'at_migration_owner'" in upgrade


def test_mover_writes_remain_insert_only_and_have_no_destructive_privileges() -> None:
    upgrade = offline_sql(_migration())

    class Downgrade:
        upgrade = staticmethod(_migration().downgrade)

    downgrade = offline_sql(Downgrade)
    for sql in (upgrade, downgrade):
        assert not re.search(r"\b(?:DELETE|TRUNCATE)\b", sql)
    assert not _privileges(upgrade, "UPDATE")


def test_hk9626_snapshot_symbol_select_is_not_regranted_or_revoked() -> None:
    migration = _migration()
    assert "symbol" not in SELECT_COLUMNS["public.invest_momentum_event_snapshots"]

    class Downgrade:
        upgrade = staticmethod(migration.downgrade)

    assert "SELECT (symbol) ON TABLE public.invest_momentum_event_snapshots" not in (
        offline_sql(migration)
    )
    assert "SELECT (symbol) ON TABLE public.invest_momentum_event_snapshots" not in (
        offline_sql(Downgrade)
    )

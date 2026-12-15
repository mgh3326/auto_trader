"""hk 9058: keep barlab snapshot grants explicit and conditional."""

import re
from decimal import Decimal
from pathlib import Path

from alembic.script import ScriptDirectory

from app.models.invest_screener_snapshot import InvestScreenerSnapshot
from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261215_hk9058_barlab_snaps"
PREVIOUS = "20261215_hk9050_barlab_input"
TABLE = "public.invest_screener_snapshots"
SEQUENCE = "public.invest_screener_snapshots_id_seq"
WRITER = "at_barlab_writer"
READER = "at_barlab_reader"
WRITER_LOGIN = "barlab_writer_login"
READER_LOGIN = "barlab_reader_login"
UPDATE_COLUMNS = {
    "latest_close",
    "prev_close",
    "change_amount",
    "change_rate",
    "consecutive_up_days",
    "week_change_rate",
    "closes_window",
    "daily_volume",
    "daily_turnover",
    "market_cap",
    "market_cap_source",
    "market_cap_snapshot_date",
    "support_price",
    "support_kind",
    "support_strength",
    "dist_to_support_pct",
    "support_computed_at",
    "source",
    "computed_at",
    "updated_at",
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


def test_revision_follows_the_previous_head_and_fits_version_column() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.revision == REVISION
    assert len(REVISION) <= 32
    assert migration.down_revision == PREVIOUS
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_granted_update_columns_exist_in_the_snapshot_model() -> None:
    assert UPDATE_COLUMNS <= set(InvestScreenerSnapshot.__table__.columns.keys())


def test_at_snapshot_golden_row_keeps_trailing_decimal_zeros() -> None:
    # barlab golden comparisons must preserve AT's declared Numeric scales.
    row = InvestScreenerSnapshot(
        latest_close=Decimal("12.340000"),
        change_rate=Decimal("1.2000"),
        week_change_rate=Decimal("0.0500"),
    )
    assert str(row.latest_close) == "12.340000"
    assert str(row.change_rate) == "1.2000"
    assert str(row.week_change_rate) == "0.0500"


def test_upgrade_grants_reader_and_writer_only_the_snapshot_privileges() -> None:
    upgrade = offline_sql(_migration())
    expected = {
        ("SELECT, INSERT ON TABLE", TABLE, WRITER),
        ("SELECT ON TABLE", TABLE, READER),
        ("USAGE, SELECT ON SEQUENCE", SEQUENCE, WRITER),
    }
    grants = set(
        re.findall(
            r"GRANT\s+(SELECT, INSERT|SELECT|USAGE, SELECT)\s+ON\s+(TABLE|SEQUENCE)\s+([\w.]+)\s+TO\s+(\w+);",
            upgrade,
        )
    )
    normalized = {
        (f"{privilege} ON {kind}", name, role) for privilege, kind, name, role in grants
    }
    assert normalized == expected

    update = re.search(
        rf"GRANT UPDATE \((.*?)\) ON TABLE {TABLE} TO {WRITER};", upgrade
    )
    assert update
    assert set(update.group(1).split(", ")) == UPDATE_COLUMNS
    for forbidden in (
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "CREATE ROLE",
        "DELETE",
        "TRUNCATE",
    ):
        assert forbidden not in upgrade


def test_downgrade_revokes_exactly_the_snapshot_privileges() -> None:
    downgrade = _offline_downgrade(_migration())
    assert set(
        re.findall(
            rf"REVOKE (SELECT, INSERT) ON TABLE {TABLE} FROM {WRITER};", downgrade
        )
    ) == {"SELECT, INSERT"}
    update = re.search(
        rf"REVOKE UPDATE \((.*?)\) ON TABLE {TABLE} FROM {WRITER};", downgrade
    )
    assert update and set(update.group(1).split(", ")) == UPDATE_COLUMNS
    assert f"REVOKE USAGE, SELECT ON SEQUENCE {SEQUENCE} FROM {WRITER};" in downgrade
    assert f"REVOKE SELECT ON TABLE {TABLE} FROM {READER};" in downgrade
    assert not re.search(r"\bGRANT\b", downgrade)


def test_grants_require_both_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())
    for role, login, warning in (
        (WRITER, WRITER_LOGIN, "barlab writer public grants skipped"),
        (READER, READER_LOGIN, "barlab reader public grants skipped"),
    ):
        assert re.search(
            rf"IF EXISTS \(SELECT 1 FROM pg_catalog\.pg_roles WHERE rolname = '{role}'\)"
            rf"\s+AND EXISTS \(SELECT 1 FROM pg_catalog\.pg_roles WHERE rolname = '{login}'\) THEN",
            upgrade,
        )
        assert f"RAISE WARNING '{warning}: group or login is absent';" in upgrade
    assert "must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    for name in (TABLE, SEQUENCE):
        assert f"pg_catalog.to_regclass('{name}')" in upgrade
        assert f"RAISE EXCEPTION 'Missing barlab grant object {name}';" in upgrade


def test_runbook_and_contract_describe_the_upsert_writer_grants() -> None:
    runbook = Path("docs/runbooks/barlab-postgres-writer.md").read_text(
        encoding="utf-8"
    )
    contract = Path(
        "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")
    assert f"20261215_hk9050_barlab_input:{REVISION}" in runbook
    assert REVISION in contract
    for column in UPDATE_COLUMNS:
        assert column in runbook
        assert f"`{column}`" in contract

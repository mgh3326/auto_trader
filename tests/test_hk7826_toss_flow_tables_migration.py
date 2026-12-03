"""hk 7826: preserve Toss investor-flow and sector snapshots append-only."""

import importlib.util
import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261201_hk7826_toss_flow"
PARENT = "20261201_hk7868_hold_drop"
ROLE = "at_marketdata_writer"
TABLES = {
    "toss_investor_ranking_snapshots",
    "toss_investor_ranking_rows",
    "toss_sector_tree_versions",
    "toss_sectors",
    "toss_sector_members",
    "toss_sector_ranking_snapshots",
    "toss_sector_ranking_rows",
}
MIGRATION_PATH = ROOT / "alembic/versions/20261201_hk7826_toss_flow_tables.py"


def _migration():
    spec = importlib.util.spec_from_file_location("hk7826_toss_flow", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_and_snapshot_shapes() -> None:
    migration = _migration()
    directory = ScriptDirectory(str(ROOT / "alembic"))
    revision = directory.get_revision(REVISION)
    assert revision.revision == REVISION
    assert revision.down_revision == PARENT
    upgrade = offline_sql(migration)

    for table in TABLES:
        assert f"CREATE TABLE research.{table}" in upgrade
        assert f"BEFORE UPDATE OR DELETE OR TRUNCATE ON research.{table}" in upgrade
        assert f"ENABLE ALWAYS TRIGGER trg_{table}_append_only" in upgrade
    assert "UNIQUE (investor, side, ranked_at)" in upgrade
    assert "amount_krw NUMERIC NOT NULL" in upgrade
    assert "quantity" not in upgrade.lower()
    assert "content_sha256 ~ '^[0-9a-f]{64}$'" in upgrade
    assert "UNIQUE (content_sha256)" in upgrade
    assert "UNIQUE (market, ranking_type, duration, content_sha256)" not in upgrade
    assert "provider_time_reason = 'not_provided'" in upgrade
    assert "change_rate NUMERIC" in upgrade
    assert "trading_amount NUMERIC" in upgrade
    assert "market_cap NUMERIC" in upgrade


def test_conditional_grants_allow_only_insert_and_approved_column_reads() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    writer_grants = set(
        re.findall(
            r"GRANT (.+?) ON TABLE research\.[a-z_]+ TO at_marketdata_writer;",
            upgrade,
        )
    )
    reader_grants = set(
        re.findall(
            r"GRANT (.+?) ON TABLE research\.[a-z_]+ TO at_factortrail_reader;", upgrade
        )
    )
    app_grants = set(
        re.findall(r"GRANT (.+?) ON TABLE research\.[a-z_]+ TO at_app;", upgrade)
    )
    assert writer_grants == {
        "INSERT",
        "SELECT (id)",
        "SELECT (market, ranking_type, duration, content_sha256, first_received_at)",
    }
    assert reader_grants == {"SELECT"}
    assert app_grants == {"SELECT"}
    assert (
        "REVOKE ALL ON TABLE research.toss_investor_ranking_snapshots FROM PUBLIC;"
        in upgrade
    )
    assert (
        "REVOKE ALL ON TABLE research.toss_investor_ranking_snapshots FROM at_marketdata_writer;"
        in upgrade
    )
    assert (
        "GRANT SELECT ON TABLE research.toss_investor_ranking_snapshots TO at_factortrail_reader;"
        in upgrade
    )
    assert (
        "GRANT SELECT ON TABLE research.toss_investor_ranking_snapshots TO at_app;"
        in upgrade
    )
    assert "rolname = 'at_marketdata_writer'" in upgrade
    assert "rolname = 'at_factortrail_reader'" in upgrade
    assert "rolname = 'at_app'" in upgrade
    for table in (
        "toss_investor_ranking_snapshots",
        "toss_sector_tree_versions",
        "toss_sector_ranking_snapshots",
    ):
        assert (
            f"GRANT SELECT (id) ON TABLE research.{table} TO at_marketdata_writer;"
            in upgrade
        )
        assert (
            f"GRANT USAGE ON SEQUENCE research.{table}_id_seq TO at_marketdata_writer;"
            in upgrade
        )
    assert upgrade.count("GRANT USAGE ON SEQUENCE research.") == 3
    assert (
        "GRANT SELECT (market, ranking_type, duration, content_sha256, first_received_at) "
        "ON TABLE research.toss_sector_ranking_snapshots TO at_marketdata_writer;"
        in upgrade
    )
    assert (
        "GRANT SELECT (id) ON TABLE research.toss_investor_ranking_rows "
        "TO at_marketdata_writer;" not in upgrade
    )


def test_writer_can_allocate_identity_header_ids() -> None:
    upgrade = offline_sql(_migration())
    sequence_grants = set(
        re.findall(
            r"GRANT USAGE ON SEQUENCE research\.([a-z_]+_id_seq) "
            r"TO at_marketdata_writer;",
            upgrade,
        )
    )
    assert sequence_grants == {
        "toss_investor_ranking_snapshots_id_seq",
        "toss_sector_tree_versions_id_seq",
        "toss_sector_ranking_snapshots_id_seq",
    }


def test_downgrade_refuses_any_populated_table(monkeypatch) -> None:
    migration = _migration()
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    assert (
        "LOCK TABLE " + ", ".join(f"research.{table}" for table in migration.TABLES)
        in downgrade
    )
    for table in migration.TABLES:
        assert f"IF EXISTS (SELECT 1 FROM research.{table})" in downgrade
        assert (
            f"cannot downgrade nonempty Toss flow table research.{table}" in downgrade
        )


def test_contract_documents_collection_and_append_only_boundary() -> None:
    contract = Path(
        "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")
    normalized = " ".join(contract.split())
    assert "### Toss investor flow and sector snapshots (hk 7826)" in normalized
    assert "provider_time_reason='not_provided'" in normalized
    assert "`at_marketdata_writer` receives INSERT on all seven tables" in normalized
    assert "serializes each `(market, ranking_type, duration)` series" in normalized
    assert "Sector tree hashes remain globally unique" in normalized
    assert "`USAGE` on the three identity sequences" in normalized


def test_factortrail_recovery_orders_closed_7788_grants_before_hk7826() -> None:
    runbook = Path("docs/runbooks/factortrail-postgres-reader.md").read_text(
        encoding="utf-8"
    )
    assert "## Recover hk 7826 Toss reader grants" in runbook
    assert "20261201_hk7788_ft_reader" in runbook
    assert "20261201_hk7868_hold_drop:20261201_hk7826_toss_flow" in runbook
    for table in TABLES:
        assert table in runbook
    assert "Do not replay the hk 7788 grant block after applying hk 7826" in runbook

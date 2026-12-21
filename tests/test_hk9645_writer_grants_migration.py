"""Offline contract tests for the second Fillwire market-data grants batch."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9645_writer_grants"
PREVIOUS = "20261221_hk9631_writer_grants"
WRITER = "at_marketdata_writer"
NEW_TABLES = {
    "market_event_values",
    "market_event_ingestion_partitions",
    "market_event_sources",
    "research_reports",
    "research_report_ingestion_runs",
    "kr_market_breadth",
    "kr_market_investor_net",
    "kr_market_investor_net_revisions",
    "kr_market_investor_intraday",
    "kr_market_deposit_credit",
    "investor_flow_snapshots",
}
SELECT_TABLES = NEW_TABLES - {
    "kr_market_breadth",
    "kr_market_investor_intraday",
    "kr_market_deposit_credit",
}
UPDATE_TABLES = {
    "market_event_values",
    "market_event_ingestion_partitions",
    "research_reports",
    "research_report_ingestion_runs",
    "investor_flow_snapshots",
}


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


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
        if "tests/test_hk9645_writer_grants_migration.py"
        in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_roundtrip_scopes_all_privileges_and_preserves_prior_grants() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)

    class Downgrade:
        upgrade = staticmethod(migration.downgrade)

    downgrade = offline_sql(Downgrade)
    granted = re.findall(rf"GRANT (.+?) TO {WRITER};", upgrade)
    revoked = re.findall(rf"REVOKE (.+?) FROM {WRITER};", downgrade)
    assert granted == revoked

    sequences = {
        f"USAGE ON SEQUENCE public.{table}_id_seq"
        for table in NEW_TABLES
        if not table.startswith("kr_market_")
    }
    assert {item for item in granted if " ON SEQUENCE " in item} == sequences

    table_grants = set()
    for privilege, expected in (
        ("SELECT", SELECT_TABLES),
        ("INSERT", NEW_TABLES),
        ("UPDATE", UPDATE_TABLES),
    ):
        statements = {
            item
            for item in granted
            if re.fullmatch(
                rf"{privilege} \(\w+(?:, \w+)*\) ON TABLE public\.\w+", item
            )
        }
        assert {item.rsplit(".", 1)[1] for item in statements} == expected
        table_grants |= statements
    assert len(granted) == len(table_grants | sequences)
    assert f"rolname = '{WRITER}'" in upgrade
    assert "rolname = 'fillwire_marketdata_login'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    for table in NEW_TABLES:
        assert f"pg_catalog.to_regclass('public.{table}')" in upgrade
    for sql in (upgrade, downgrade):
        assert not re.search(r"\b(?:DELETE|TRUNCATE|TRIGGER|FUNCTION)\b", sql)


def test_insert_columns_cover_orm_flush_and_insert_only_writers() -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sqlalchemy import inspect
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import persistence

    from app.models.kr_market_daily import (
        KRMarketBreadth,
        KRMarketDepositCredit,
        KRMarketInvestorIntraday,
        KRMarketInvestorNet,
        KRMarketInvestorNetRevision,
    )
    from app.models.market_events import MarketEventIngestionPartition, MarketEventValue
    from app.models.research_reports import ResearchReport, ResearchReportIngestionRun

    migration = _migration()
    dialect = postgresql.dialect()
    connection = SimpleNamespace(dialect=dialect)
    for obj in (
        MarketEventIngestionPartition(status="pending"),
        MarketEventValue(),
        ResearchReport(
            first_received_at=datetime.now(UTC),
            attribution_full_text_exported=False,
            attribution_pdf_body_exported=False,
            symbol_candidates=[],
        ),
        ResearchReportIngestionRun(report_count=0, errors=[], flags=[]),
    ):
        state = inspect(obj)
        table = state.mapper.local_table
        ((_, _, params, _, _, _, _, _),) = persistence._collect_insert_commands(
            table, [(state, state.dict, state.mapper, connection)]
        )
        compiled = (
            table.insert().values(params).return_defaults().compile(dialect=dialect)
        )
        name = f"public.{table.name}"
        assert set(compiled.params) == set(migration.INSERT_COLUMNS[name])
        assert set(table.columns.keys()) == set(migration.SELECT_COLUMNS[name])

    for model in (
        KRMarketBreadth,
        KRMarketDepositCredit,
        KRMarketInvestorIntraday,
        KRMarketInvestorNet,
        KRMarketInvestorNetRevision,
    ):
        table = model.__table__
        assert (
            tuple(table.columns.keys())
            == migration.INSERT_COLUMNS[f"public.{table.name}"]
        )


def test_upsert_and_partition_columns_keep_observation_keys_immutable() -> None:
    from app.models.investor_flow_snapshot import InvestorFlowSnapshot

    migration = _migration()
    updates = migration.UPDATE_COLUMNS
    partition_columns = {
        "status",
        "event_count",
        "started_at",
        "finished_at",
        "last_error",
        "retry_count",
        "source_request_hash",
        "updated_at",
    }
    assert set(updates["public.market_event_ingestion_partitions"]) == partition_columns
    assert set(updates["public.market_event_values"]) == {
        "actual",
        "forecast",
        "previous",
        "revised_previous",
        "unit",
        "surprise",
        "surprise_pct",
        "released_at",
        "value_details",
        "updated_at",
    }
    assert set(updates["public.research_report_ingestion_runs"]) == {
        "finished_at",
        "inserted_count",
        "skipped_count",
        "errors",
    }
    assert not {
        "id",
        "dedup_key",
        "first_received_at",
        "ingestion_run_id",
        "created_at",
    } & set(updates["public.research_reports"])
    table = "public.investor_flow_snapshots"
    fields = set(InvestorFlowSnapshot.__table__.columns.keys()) - {
        "id",
        "created_at",
        "updated_at",
    }
    mutable_fields = fields - {"market", "symbol", "snapshot_date", "source"}
    assert set(migration.INSERT_COLUMNS[table]) == fields
    assert set(updates[table]) == mutable_fields | {"updated_at"}
    arbiter = next(
        constraint
        for constraint in InvestorFlowSnapshot.__table__.constraints
        if constraint.name == "uq_investor_flow_snapshots_market_symbol_date_source"
    )
    assert set(migration.SELECT_COLUMNS[table]) == (
        mutable_fields | set(arbiter.columns.keys()) | {"id"}
    )

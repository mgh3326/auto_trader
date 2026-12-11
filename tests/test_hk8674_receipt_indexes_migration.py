"""hk 8674: receipt-time indexes for the candidate-scoring follower reads."""

from __future__ import annotations

import ast
import importlib.util
import io
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.invest_momentum_event_snapshot import InvestMomentumEventSnapshot
from app.models.investor_flow_snapshot import InvestorFlowSnapshot
from app.models.market_events import MarketEvent, MarketEventRevision

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_PATH = _VERSIONS / "20261211_hk8674_receipt_indexes.py"
_SPEC = importlib.util.spec_from_file_location("hk8674_receipt_indexes", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
MIGRATION = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(MIGRATION)


def _sql(fn_name: str) -> str:
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    original_op = MIGRATION.op
    MIGRATION.op = Operations(context)
    try:
        getattr(MIGRATION, fn_name)()
    finally:
        MIGRATION.op = original_op
    return output.getvalue()


def test_migration_runs_in_one_autocommit_block_per_direction() -> None:
    source = _PATH.read_text(encoding="utf-8")
    assert source.count("autocommit_block()") == 2
    assert source.count("SET lock_timeout = '5s'") == 2
    assert source.count("RESET lock_timeout") == 2


def test_upgrade_indexes_hypertables_per_chunk_and_plain_tables_concurrently() -> None:
    sql = _sql("upgrade")
    # Hypertables reject CONCURRENTLY; they are built one transaction per chunk.
    for index, table, columns in (
        (
            "ix_research_kr_candles_1m_retrieved_at",
            "research.kr_candles_1m",
            "retrieved_at",
        ),
        (
            "ix_research_us_candles_1m_retrieved_at",
            "research.us_candles_1m",
            "retrieved_at",
        ),
        ("ix_crypto_candles_1m_ingested_at", "public.crypto_candles_1m", "ingested_at"),
    ):
        assert (
            f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({columns}) "
            "WITH (timescaledb.transaction_per_chunk)"
        ) in sql
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index}" not in sql
    for index, table, columns in (
        (
            "ix_market_events_market_first_received",
            "public.market_events",
            "market, first_received_at",
        ),
        (
            "ix_market_event_revisions_observed_at",
            "public.market_event_revisions",
            "observed_at",
        ),
        ("ix_research_kr_rsi_5m_stored_at", "research.kr_rsi_5m", "stored_at"),
        (
            "ix_investor_flow_snapshots_market_snapshot_date",
            "public.investor_flow_snapshots",
            "market, snapshot_date",
        ),
    ):
        assert (
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} ON {table} ({columns})"
        ) in sql
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_invest_momentum_event_snapshots_market_snapshot_cover "
        "ON public.invest_momentum_event_snapshots (market, snapshot_at) "
        "INCLUDE (symbol, rank, created_at, updated_at, collected_at, first_received_at)"
    ) in sql
    assert sql.count("CREATE INDEX") == len(MIGRATION.INDEXES) == 8


def test_downgrade_drops_every_index_with_the_matching_mode() -> None:
    sql = _sql("downgrade")
    for spec in MIGRATION.INDEXES:
        if spec.hypertable:
            assert f"DROP INDEX IF EXISTS {spec.qualified_name}" in sql
            assert f"DROP INDEX CONCURRENTLY IF EXISTS {spec.qualified_name}" not in sql
        else:
            assert f"DROP INDEX CONCURRENTLY IF EXISTS {spec.qualified_name}" in sql


def test_failed_hypertable_build_removes_the_half_built_index() -> None:
    # IF NOT EXISTS would skip chunks still missing the index on a re-run.
    source = _PATH.read_text(encoding="utf-8")
    assert "except Exception:" in source
    assert "drop_statement(spec, hypertable=True)" in source


def test_single_head_chain_follows_hk8667() -> None:
    revisions: dict[str, set[str]] = {}
    for path in _VERSIONS.glob("*.py"):
        values: dict[str, list[str]] = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            target = value = None
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target, value = node.target.id, node.value
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target, value = node.targets[0].id, node.value
            if target in {"revision", "down_revision"} and value is not None:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    values[target] = [value.value]
                elif isinstance(value, ast.Tuple | ast.List):
                    values[target] = [
                        e.value for e in value.elts if isinstance(e, ast.Constant)
                    ]
        if "revision" in values:
            revisions[values["revision"][0]] = set(values.get("down_revision", []))
    parents = set().union(*revisions.values())
    assert [r for r in revisions if r not in parents] == [MIGRATION.revision]
    assert revisions[MIGRATION.revision] == {"20261211_hk8667_news_idx_drop"}


def _index_names(model) -> set[str]:
    return {index.name for index in model.__table__.indexes}


def test_orm_metadata_declares_the_orm_backed_indexes() -> None:
    assert "ix_market_events_market_first_received" in _index_names(MarketEvent)
    assert "ix_market_event_revisions_observed_at" in _index_names(MarketEventRevision)
    assert "ix_investor_flow_snapshots_market_snapshot_date" in _index_names(
        InvestorFlowSnapshot
    )
    cover = next(
        i
        for i in InvestMomentumEventSnapshot.__table__.indexes
        if i.name == "ix_invest_momentum_event_snapshots_market_snapshot_cover"
    )
    assert [c.name for c in cover.columns] == ["market", "snapshot_at"]
    assert cover.dialect_options["postgresql"]["include"] == [
        "symbol",
        "rank",
        "created_at",
        "updated_at",
        "collected_at",
        "first_received_at",
    ]

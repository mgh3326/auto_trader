"""Index the receipt-time reads of the candidate-scoring follower (hk 8674).

``scan_receipts`` (changes.py) filters each source on its receipt column
(``retrieved_at`` / ``ingested_at`` / ``first_received_at`` / ``observed_at`` /
``stored_at``) over a 30 minute window. No index served those columns, so every
call scanned whole hypertable chunks or tables. Each receipt column below gets
one narrow btree. The momentum reader and the investor-flow partition probe get
one index each as well. No query changes; results are identical.

Hypertables (TimescaleDB) do not support ``CREATE INDEX CONCURRENTLY``. They are
indexed with ``timescaledb.transaction_per_chunk`` (one transaction per chunk,
each holding a SHARE lock on that chunk only while it builds). Plain tables use
``CREATE INDEX CONCURRENTLY``. Both run in an autocommit block with a short
lock_timeout. A failed hypertable build drops the half-built index so a re-run
starts clean (``IF NOT EXISTS`` would otherwise skip the chunks still missing it).
"""

# expand-contract: contract-step 8674
from __future__ import annotations

from typing import NamedTuple

from sqlalchemy import text

from alembic import op

revision = "20261211_hk8674_receipt_idx"
down_revision = "20261211_hk8667_news_idx_drop"
branch_labels = None
depends_on = None


class IndexSpec(NamedTuple):
    name: str
    schema: str
    table: str
    columns: str
    include: str = ""
    hypertable: bool = False

    @property
    def qualified_table(self) -> str:
        return f"{self.schema}.{self.table}"

    @property
    def qualified_name(self) -> str:
        return f"{self.schema}.{self.name}"


INDEXES: tuple[IndexSpec, ...] = (
    # scan_receipts sources.
    IndexSpec(
        "ix_research_kr_candles_1m_retrieved_at",
        "research",
        "kr_candles_1m",
        "retrieved_at",
        hypertable=True,
    ),
    IndexSpec(
        "ix_research_us_candles_1m_retrieved_at",
        "research",
        "us_candles_1m",
        "retrieved_at",
        hypertable=True,
    ),
    IndexSpec(
        "ix_crypto_candles_1m_ingested_at",
        "public",
        "crypto_candles_1m",
        "ingested_at",
        hypertable=True,
    ),
    IndexSpec(
        "ix_market_events_market_first_received",
        "public",
        "market_events",
        "market, first_received_at",
    ),
    IndexSpec(
        "ix_market_event_revisions_observed_at",
        "public",
        "market_event_revisions",
        "observed_at",
    ),
    IndexSpec(
        "ix_research_kr_rsi_5m_stored_at",
        "research",
        "kr_rsi_5m",
        "stored_at",
    ),
    # candidate_scoring.inputs._MOMENTUM: the guards (created_at, updated_at,
    # collected_at, first_received_at) and the aggregate inputs (symbol, rank)
    # are included so the seven-day window is answered from the index.
    IndexSpec(
        "ix_invest_momentum_event_snapshots_market_snapshot_cover",
        "public",
        "invest_momentum_event_snapshots",
        "market, snapshot_at",
        include="symbol, rank, created_at, updated_at, collected_at, first_received_at",
    ),
    # max(snapshot_date) WHERE market = $1 AND snapshot_date < $2.
    IndexSpec(
        "ix_investor_flow_snapshots_market_snapshot_date",
        "public",
        "investor_flow_snapshots",
        "market, snapshot_date",
    ),
)

_INVALID_INDEX = text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_index
        WHERE indexrelid = to_regclass(:index_name)
          AND indrelid = to_regclass(:table_name)
          AND NOT indisvalid
    )
""")
_TABLE_EXISTS = text("SELECT to_regclass(:table_name) IS NOT NULL")
_TIMESCALE_VIEW = text(
    "SELECT to_regclass('timescaledb_information.hypertables') IS NOT NULL"
)
_IS_HYPERTABLE = text("""
    SELECT EXISTS (
        SELECT 1 FROM timescaledb_information.hypertables
        WHERE hypertable_schema = :schema AND hypertable_name = :table
    )
""")


def create_statement(spec: IndexSpec, *, hypertable: bool) -> str:
    include = f" INCLUDE ({spec.include})" if spec.include else ""
    if hypertable:
        return (
            f"CREATE INDEX IF NOT EXISTS {spec.name} ON {spec.qualified_table} "
            f"({spec.columns}){include} WITH (timescaledb.transaction_per_chunk)"
        )
    return (
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {spec.name} "
        f"ON {spec.qualified_table} ({spec.columns}){include}"
    )


def drop_statement(spec: IndexSpec, *, hypertable: bool) -> str:
    if hypertable:
        return f"DROP INDEX IF EXISTS {spec.qualified_name}"
    return f"DROP INDEX CONCURRENTLY IF EXISTS {spec.qualified_name}"


def _is_hypertable(spec: IndexSpec, *, offline: bool) -> bool:
    if offline:
        # Offline rendering cannot ask the database; render the production form.
        return spec.hypertable
    if not spec.hypertable:
        return False
    bind = op.get_bind()
    if not bind.scalar(_TIMESCALE_VIEW):
        return False
    return bool(
        bind.scalar(_IS_HYPERTABLE, {"schema": spec.schema, "table": spec.table})
    )


def upgrade() -> None:
    migration = op.get_context()
    offline = migration.as_sql
    with migration.autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            for spec in INDEXES:
                if not offline and not op.get_bind().scalar(
                    _TABLE_EXISTS, {"table_name": spec.qualified_table}
                ):
                    continue
                hypertable = _is_hypertable(spec, offline=offline)
                if (
                    not offline
                    and not hypertable
                    and op.get_bind().scalar(
                        _INVALID_INDEX,
                        {
                            "index_name": spec.qualified_name,
                            "table_name": spec.qualified_table,
                        },
                    )
                ):
                    op.execute(drop_statement(spec, hypertable=False))
                try:
                    op.execute(create_statement(spec, hypertable=hypertable))
                except Exception:
                    if hypertable:
                        # Chunks may be only partly indexed; IF NOT EXISTS would
                        # skip them on a re-run, so remove the whole index.
                        op.execute(drop_statement(spec, hypertable=True))
                    raise
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    migration = op.get_context()
    offline = migration.as_sql
    with migration.autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            for spec in reversed(INDEXES):
                hypertable = _is_hypertable(spec, offline=offline)
                op.execute(drop_statement(spec, hypertable=hypertable))
        finally:
            op.execute("RESET lock_timeout")

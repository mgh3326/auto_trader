"""Index the retrospective window and ordered price reads (hk 8639)."""

# expand-contract: contract-step 8639
from sqlalchemy import text

from alembic import op

revision = "20261209_hk8639_retro_indexes"
down_revision = "20261209_hk8601_kr_intraday"
branch_labels = None
depends_on = None

_INDEXES = (
    (
        "ix_decision_evidence_market_symbol_time",
        "decision_evidence",
        "market, symbol, decided_at, id",
    ),
    (
        "ix_decision_reference_prices_decision_id_id",
        "decision_reference_prices",
        "decision_id, id",
    ),
    (
        "ix_trade_journals_account_status_exit_date_id",
        "trade_journals",
        "account_type, status, exit_date, id",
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


def upgrade() -> None:
    migration = op.get_context()
    with migration.autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            for index, table, columns in _INDEXES:
                if not migration.as_sql and op.get_bind().scalar(
                    _INVALID_INDEX,
                    {"index_name": f"review.{index}", "table_name": f"review.{table}"},
                ):
                    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS review.{index}")
                op.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} "
                    f"ON review.{table} ({columns})"
                )
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            for index, _table, _columns in reversed(_INDEXES):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS review.{index}")
        finally:
            op.execute("RESET lock_timeout")

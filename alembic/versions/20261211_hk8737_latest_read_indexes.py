"""Index the valuation computation maximum and latest eligible Upbit books."""

# expand-contract: contract-step 8737
from sqlalchemy import text

from alembic import op

revision = "20261211_hk8737_latest_reads"
down_revision = "20261211_hk8724_market_snapshot"
branch_labels = None
depends_on = None

_INDEXES = (
    (
        "ix_market_valuation_snapshots_market_computed",
        "market_valuation_snapshots",
        "(market, computed_at)",
    ),
    (
        "ix_upbit_exec_candidate_rows_market_book",
        "upbit_exec_candidate_rows",
        "(market, book_received_at DESC, snapshot_id DESC) WHERE book_received_at IS NOT NULL",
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
            for index, table, definition in _INDEXES:
                if not migration.as_sql and op.get_bind().scalar(
                    _INVALID_INDEX,
                    {"index_name": f"public.{index}", "table_name": f"public.{table}"},
                ):
                    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{index}")
                op.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} "
                    f"ON public.{table} {definition}"
                )
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            for index, _, _ in reversed(_INDEXES):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{index}")
        finally:
            op.execute("RESET lock_timeout")

"""Add append-only Upbit watch-vs-executable candidate snapshots (hk 7356)."""

# expand-contract: contract-step 7356

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7356_upbit_exec"
down_revision: str | Sequence[str] | None = "20261129_hk7347_krx_short_bal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SNAPSHOTS = "upbit_exec_candidate_snapshots"
ROWS = "upbit_exec_candidate_rows"
TABLES = (ROWS, SNAPSHOTS)
TRIGGER_FUNCTION = "upbit_exec_candidates_reject_mutation"

REASON_VALUES = (
    "spread_wide",
    "depth_thin",
    "stale_book",
    "book_unavailable",
    "warning",
    "caution",
    "unknown_event_state",
    "deposit_withdrawal_suspended",
    "delisting_notice",
)
REASONS_CHECK = (
    "reasons <@ ARRAY["
    + ",".join(f"'{value}'" for value in REASON_VALUES)
    + "]::text[] AND (executable = (cardinality(reasons) = 0))"
)

# Idempotent guard DDL. The test schema bootstrap reads this tuple (one source).
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    *(
        statement
        for table in TABLES
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_{table}_insert_only ON {table}",
            f"CREATE TRIGGER trg_{table}_insert_only BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
            f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}",
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
        )
    ),
)
# Stage-4 role may not exist in development or CI databases.
GRANT_DDL = (
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON {SNAPSHOTS} TO at_app;
    GRANT SELECT, INSERT ON {ROWS} TO at_app;
    GRANT USAGE, SELECT ON SEQUENCE {SNAPSHOTS}_id_seq TO at_app;
    END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        SNAPSHOTS,
        sa.Column("id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("observed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("anchor_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("origin", sa.String(10), nullable=False),
        sa.Column("rules_version", sa.String(40), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("universe_size", sa.Integer(), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False),
        sa.Column("executable_count", sa.Integer(), nullable=False),
        sa.Column("benchmark_known", sa.Boolean(), nullable=False),
        sa.Column(
            "notice_feed", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("warnings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("origin IN ('mcp', 'cli')", name="origin"),
        sa.CheckConstraint(
            "candidate_count >= 0 AND executable_count >= 0 "
            "AND executable_count <= candidate_count",
            name="counts",
        ),
    )
    op.create_table(
        ROWS,
        sa.Column("snapshot_id", sa.BigInteger(), nullable=False),
        sa.Column("market", sa.String(30), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("reasons", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("strength_rank_1h", sa.Integer(), nullable=True),
        sa.Column("strength_rank_24h", sa.Integer(), nullable=True),
        sa.Column("value_rank_24h", sa.Integer(), nullable=True),
        sa.Column("relative_strength_1h_pp", sa.Numeric(), nullable=True),
        sa.Column("relative_strength_24h_pp", sa.Numeric(), nullable=True),
        sa.Column("traded_value_24h_krw", sa.Numeric(), nullable=True),
        sa.Column("best_bid", sa.Numeric(), nullable=True),
        sa.Column("best_ask", sa.Numeric(), nullable=True),
        sa.Column("spread_bp", sa.Numeric(), nullable=True),
        sa.Column("book_received_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("market_event_state", sa.Text(), nullable=False),
        sa.Column("deposit_withdrawal", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(["snapshot_id"], [f"{SNAPSHOTS}.id"]),
        sa.PrimaryKeyConstraint("snapshot_id", "market"),
        sa.CheckConstraint("market ~ '^KRW-[A-Z0-9]{1,20}$'", name="market"),
        sa.CheckConstraint(REASONS_CHECK, name="reasons"),
    )
    # expand-contract: contract-step 7356
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7356
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    connection = op.get_bind()
    for table in TABLES:
        connection.execute(
            sa.text(f"LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE")
        )
    for table in TABLES:
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM public.{table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    for table in TABLES:
        # expand-contract: contract-step 7356
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        # expand-contract: contract-step 7356
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_insert_only ON {table}")
    op.drop_table(ROWS)
    op.drop_table(SNAPSHOTS)
    # expand-contract: contract-step 7356
    op.execute(f"DROP FUNCTION IF EXISTS public.{TRIGGER_FUNCTION}()")

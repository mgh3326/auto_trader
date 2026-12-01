"""Add append-only Toss AI signal tables (hk 7857)."""

# expand-contract: contract-step 7857

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261201_hk7857_toss_ai"
down_revision: str | Sequence[str] | None = "20261201_hk7826_toss_flow"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNALS = "toss_ai_signals"
NEWS = "toss_ai_signal_news"
TABLES = (NEWS, SIGNALS)
TRIGGER_FUNCTION = "toss_ai_signals_reject_mutation"

# Idempotent guard DDL.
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
    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN\n"
    f"    GRANT SELECT, INSERT ON {SIGNALS} TO at_app;\n"
    f"    GRANT SELECT, INSERT ON {NEWS} TO at_app;\n"
    "END IF; END $$"
)


def upgrade() -> None:
    op.create_table(
        SIGNALS,
        sa.Column("trace_id", sa.Text(), primary_key=True),
        sa.Column("signal_id", sa.Text(), nullable=True),
        sa.Column("product_code", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=True),
        sa.Column("symbol_reason", sa.Text(), nullable=True),
        sa.Column("asset_type", sa.Text(), nullable=True),
        sa.Column("signal_direction", sa.Text(), nullable=True),
        sa.Column("category_type", sa.Text(), nullable=True),
        sa.Column("investment_type", sa.Text(), nullable=True),
        sa.Column("serving_type", sa.Text(), nullable=True),
        sa.Column("base_date", sa.Date(), nullable=True),
        sa.Column("base_date_raw", sa.Text(), nullable=True),
        sa.Column("observed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("observed_at_raw", sa.Text(), nullable=True),
        sa.Column("profit_loss_rate", sa.Numeric(), nullable=True),
        sa.Column("reasoning_description", sa.Text(), nullable=True),
        sa.Column("keywords", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "issue_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "related_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "first_received_at", sa.TIMESTAMP(timezone=True), nullable=False
        ),
        sa.Column(
            "ingested_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("source", sa.String(30), nullable=False),
        sa.CheckConstraint(
            "symbol IS NOT NULL OR symbol_reason IS NOT NULL",
            name="toss_ai_signals_symbol_or_reason",
        ),
        sa.CheckConstraint(
            "source = 'toss_ai_capture'", name="toss_ai_signals_source"
        ),
    )
    op.create_table(
        NEWS,
        sa.Column("trace_id", sa.Text(), primary_key=True),
        sa.Column("news_id", sa.Text(), primary_key=True),
        sa.Column("news_source", sa.Text(), nullable=True),
        sa.Column("agency_name", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("provider_created_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("provider_created_at_raw", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["trace_id"], [f"{SIGNALS}.trace_id"], name="fk_toss_ai_news_trace"
        ),
    )
    op.create_index(
        "ix_toss_ai_signals_first_received_at",
        SIGNALS,
        ["first_received_at"],
    )
    op.create_index(
        "ix_toss_ai_signals_symbol_first_received",
        SIGNALS,
        ["symbol", "first_received_at"],
    )
    op.create_index(
        "ix_toss_ai_signals_symbol_observed",
        SIGNALS,
        ["symbol", "observed_at"],
    )
    for statement in GUARD_DDL:
        op.execute(statement)
    op.execute(GRANT_DDL)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {NEWS}, {SIGNALS} IN ACCESS EXCLUSIVE MODE")
    for table in TABLES:
        op.execute(
            f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM {table}) THEN
                    RAISE EXCEPTION 'cannot downgrade nonempty Toss AI table {table}';
                END IF;
            END $$
            """
        )
    op.drop_table(NEWS)
    op.drop_table(SIGNALS)
    op.execute(f"DROP FUNCTION public.{TRIGGER_FUNCTION}()")

"""Add append-only KR short-selling, securities-lending and credit daily facts."""

# expand-contract: contract-step 7288

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7288_short_credit"
down_revision: str | None = "20261129_hk7266_squeeze_timing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "kr_short_selling_daily",
    "kr_securities_lending_daily",
    "kr_credit_trades_daily",
)


def _guard_ddl() -> tuple[str, ...]:
    """Insert-only guard: one function, then per-table row and truncate triggers."""
    statements = [
        """CREATE OR REPLACE FUNCTION public.kr_short_credit_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$"""
    ]
    for table in _TABLES:
        statements.append(f"DROP TRIGGER IF EXISTS trg_{table}_insert_only ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{table}_insert_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.kr_short_credit_reject_mutation()"
        )
        statements.append(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION public.kr_short_credit_reject_mutation()"
        )
    return tuple(statements)


GUARD_DDL: tuple[str, ...] = _guard_ddl()


def upgrade() -> None:
    op.create_table(
        "kr_short_selling_daily",
        sa.Column("symbol", sa.String(6), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("provider_updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("short_selling_volume", sa.Numeric(), nullable=False),
        sa.Column("short_selling_amount", sa.Numeric(), nullable=False),
        sa.Column("short_selling_volume_rate", sa.Numeric(), nullable=True),
        sa.Column("short_selling_amount_rate", sa.Numeric(), nullable=True),
        sa.Column(
            "null_reasons",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "trade_date"),
        sa.CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
    )
    op.create_table(
        "kr_securities_lending_daily",
        sa.Column("symbol", sa.String(6), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("provider_updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("execution_quantity", sa.Numeric(), nullable=False),
        sa.Column("repayment_quantity", sa.Numeric(), nullable=False),
        sa.Column("balance_quantity", sa.Numeric(), nullable=False),
        sa.Column("balance_amount", sa.Numeric(), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "trade_date"),
        sa.CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
    )
    op.create_table(
        "kr_credit_trades_daily",
        sa.Column("symbol", sa.String(6), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("series", sa.String(20), nullable=False),
        sa.Column("provider_updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("new_quantity", sa.Numeric(), nullable=True),
        sa.Column("return_quantity", sa.Numeric(), nullable=True),
        sa.Column("balance_quantity", sa.Numeric(), nullable=True),
        sa.Column("balance_rate", sa.Numeric(), nullable=True),
        sa.Column("trading_rate", sa.Numeric(), nullable=True),
        sa.Column(
            "null_reasons",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "trade_date", "series"),
        sa.CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
        sa.CheckConstraint(
            "series IN ('margin_loan', 'stock_loan')", name="series_known"
        ),
    )
    # expand-contract: contract-step 7288
    for statement in GUARD_DDL:
        op.execute(statement)
    # Stage-4 role may not exist in development or CI databases.
    # expand-contract: contract-step 7288
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON kr_short_selling_daily, kr_securities_lending_daily,
        kr_credit_trades_daily TO at_app; END IF; END $$"""
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in _TABLES:
        connection.execute(
            sa.text(f"LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE")
        )
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM public.{table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    for table in reversed(_TABLES):
        # expand-contract: contract-step 7288
        op.execute(f"DROP TRIGGER trg_{table}_no_truncate ON {table}")
        # expand-contract: contract-step 7288
        op.execute(f"DROP TRIGGER trg_{table}_insert_only ON {table}")
        op.drop_table(table)
    # expand-contract: contract-step 7288
    op.execute("DROP FUNCTION public.kr_short_credit_reject_mutation()")

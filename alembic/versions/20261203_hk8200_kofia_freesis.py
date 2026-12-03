"""Add append-only KOFIA FreeSIS daily statistics tables (hk 8200)."""

# expand-contract: contract-step 8200

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261203_hk8200_kofia_freesis"
down_revision: str | None = "20261202_hk8063_reduce_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "kofia_market_funds_daily",
    "kofia_credit_balance_daily",
    "kofia_securities_lending_daily",
)

_VALUE_COLUMNS = {
    "kofia_market_funds_daily": (
        "investor_deposit_krw",
        "derivatives_deposit_krw",
        "rp_balance_krw",
        "unsettled_receivable_krw",
        "forced_liquidation_krw",
        "forced_liquidation_ratio_pct",
    ),
    "kofia_credit_balance_daily": (
        "margin_loan_total_krw",
        "margin_loan_kospi_krw",
        "margin_loan_kosdaq_krw",
        "stock_loan_total_krw",
        "stock_loan_kospi_krw",
        "stock_loan_kosdaq_krw",
        "subscription_loan_krw",
        "securities_collateral_loan_krw",
    ),
    "kofia_securities_lending_daily": (
        "execution_shares",
        "repayment_shares",
        "balance_shares",
        "balance_amount_krw",
    ),
}


def _guard_ddl() -> tuple[str, ...]:
    """Insert-only guard: one function, then per-table row and truncate triggers."""
    statements = [
        """CREATE OR REPLACE FUNCTION public.kofia_freesis_reject_mutation()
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
            "FOR EACH ROW EXECUTE FUNCTION public.kofia_freesis_reject_mutation()"
        )
        statements.append(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION public.kofia_freesis_reject_mutation()"
        )
    return tuple(statements)


GUARD_DDL: tuple[str, ...] = _guard_ddl()


def _create(table: str) -> None:
    columns: list[sa.Column] = [sa.Column("trade_date", sa.Date(), nullable=False)]
    columns.extend(
        sa.Column(name, sa.Numeric(), nullable=True) for name in _VALUE_COLUMNS[table]
    )
    columns.extend(
        [
            sa.Column(
                "null_reasons",
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
            sa.Column("source", sa.String(30), nullable=False),
            sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("trade_date"),
        ]
    )
    op.create_table(table, *columns)


def upgrade() -> None:
    for table in _TABLES:
        _create(table)
    # expand-contract: contract-step 8200
    for statement in GUARD_DDL:
        op.execute(statement)
    # Stage-4 role may not exist in development or CI databases.
    # expand-contract: contract-step 8200
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON kofia_market_funds_daily, kofia_credit_balance_daily,
        kofia_securities_lending_daily TO at_app; END IF; END $$"""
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
        # expand-contract: contract-step 8200
        op.execute(f"DROP TRIGGER trg_{table}_no_truncate ON {table}")
        # expand-contract: contract-step 8200
        op.execute(f"DROP TRIGGER trg_{table}_insert_only ON {table}")
        op.drop_table(table)
    # expand-contract: contract-step 8200
    op.execute("DROP FUNCTION public.kofia_freesis_reject_mutation()")

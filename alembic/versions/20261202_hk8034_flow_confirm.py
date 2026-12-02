"""Add confirmed investor-flow revisions and provisional intraday rows (hk 8034)."""

# expand-contract: contract-step 8048
# hk 8048 only reparents this already-merged, not-yet-applied revision (down_revision);
# the module-level TABLES tuple trips the shape check when the file is touched.

# expand-contract: contract-step 8034

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261202_hk8034_flow_confirm"
down_revision: str | None = "20261202_hk8004_level_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("kr_market_investor_net_revisions", "kr_market_investor_intraday")


def upgrade() -> None:
    op.create_table(
        "kr_market_investor_net_revisions",
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("investor_code", sa.String(20), nullable=False),
        sa.Column("revision_seq", sa.Integer(), nullable=False),
        sa.Column("basis", sa.String(12), nullable=False),
        sa.Column("investor_name", sa.String(40), nullable=True),
        sa.Column("net_amount", sa.Numeric(), nullable=False),
        sa.Column("buy_amount", sa.Numeric(), nullable=True),
        sa.Column("sell_amount", sa.Numeric(), nullable=True),
        sa.Column("buy_quantity", sa.Numeric(), nullable=True),
        sa.Column("sell_quantity", sa.Numeric(), nullable=True),
        sa.Column("amount_unit", sa.String(20), nullable=False),
        sa.Column("quantity_unit", sa.String(20), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "market", "trade_date", "investor_code", "revision_seq"
        ),
        sa.CheckConstraint("market IN ('KOSPI','KOSDAQ')", name="market"),
        sa.CheckConstraint("basis IN ('tentative','confirmed')", name="basis"),
        sa.CheckConstraint("revision_seq >= 1", name="revision_seq_positive"),
    )
    op.create_table(
        "kr_market_investor_intraday",
        sa.Column("venue", sa.String(3), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("provider_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("investor_code", sa.String(20), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("provider_time_raw", sa.String(6), nullable=False),
        sa.Column("investor_name", sa.String(40), nullable=True),
        sa.Column("net_amount", sa.Numeric(), nullable=False),
        sa.Column("buy_amount", sa.Numeric(), nullable=True),
        sa.Column("sell_amount", sa.Numeric(), nullable=True),
        sa.Column("buy_quantity", sa.Numeric(), nullable=True),
        sa.Column("sell_quantity", sa.Numeric(), nullable=True),
        sa.Column("amount_unit", sa.String(20), nullable=False),
        sa.Column("quantity_unit", sa.String(20), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("venue", "market", "provider_at", "investor_code"),
        sa.CheckConstraint("venue IN ('KRX','NXT')", name="venue"),
        sa.CheckConstraint("market IN ('KOSPI','KOSDAQ')", name="market"),
        sa.CheckConstraint(
            "provider_time_raw ~ '^[0-9]{6}$'", name="provider_time_raw_format"
        ),
    )
    # Reuses the insert-only guard function created by hk 6786.
    for table in TABLES:
        # expand-contract: contract-step 8034
        op.execute(
            f"CREATE TRIGGER trg_{table}_insert_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.kr_market_daily_reject_mutation()"
        )
        # expand-contract: contract-step 8034
        op.execute(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION public.kr_market_daily_reject_mutation()"
        )
    # The Stage-4 role may not exist in development or CI databases.
    # expand-contract: contract-step 8034
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON kr_market_investor_net_revisions,
        kr_market_investor_intraday TO at_app; END IF; END $$"""
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in TABLES:
        connection.execute(
            sa.text(f"LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE")
        )
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM public.{table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    for table in reversed(TABLES):
        # expand-contract: contract-step 8034
        op.execute(f"DROP TRIGGER trg_{table}_no_truncate ON {table}")
        # expand-contract: contract-step 8034
        op.execute(f"DROP TRIGGER trg_{table}_insert_only ON {table}")
        op.drop_table(table)

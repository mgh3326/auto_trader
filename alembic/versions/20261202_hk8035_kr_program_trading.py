"""Add append-only KR program-trading observations (hk 8035).

Additive only. Revisions are new rows keyed by a monotonic revision_seq; an existing row is
never updated or deleted. ``at_app`` receives SELECT and INSERT only when that role exists.
"""

# expand-contract: contract-step 8035

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261202_hk8035_kr_program"
down_revision: str | Sequence[str] | None = (
    "20261202_hk8004_level_intent",
    "20261202_hk8034_flow_confirm",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "kr_program_trading_observations"
GUARD_FUNCTION = "kr_program_trading_reject_mutation"
AMOUNT_COLUMNS = (
    "arb_buy_amount",
    "arb_sell_amount",
    "arb_net_amount",
    "nonarb_buy_amount",
    "nonarb_sell_amount",
    "nonarb_net_amount",
    "total_buy_amount",
    "total_sell_amount",
    "total_net_amount",
)


# Insert-only guard DDL. Shared with the pytest schema bootstrap (tests/_schema_bootstrap.py),
# which builds tables with create_all and never runs this migration.
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{GUARD_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_insert_only ON {TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_insert_only BEFORE UPDATE OR DELETE ON {TABLE} "
    f"FOR EACH ROW EXECUTE FUNCTION public.{GUARD_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON {TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_no_truncate BEFORE TRUNCATE ON {TABLE} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION public.{GUARD_FUNCTION}()",
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("venue", sa.String(10), nullable=False),
        sa.Column("bizdate", sa.Date(), nullable=False),
        sa.Column("period_type", sa.String(10), nullable=False),
        sa.Column("time_bucket", sa.String(6), nullable=False, server_default=""),
        sa.Column("revision_seq", sa.Integer(), nullable=False),
        sa.Column("basis", sa.String(12), nullable=False),
        *[sa.Column(column, sa.Numeric(), nullable=False) for column in AMOUNT_COLUMNS],
        sa.Column("amount_unit", sa.String(10), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("batch_id", sa.String(64), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "market",
            "venue",
            "bizdate",
            "period_type",
            "time_bucket",
            "revision_seq",
            name="pk_kr_program_trading_observations",
        ),
        sa.CheckConstraint("market IN ('KOSPI','KOSDAQ')", name="market"),
        sa.CheckConstraint("venue IN ('KRX','NXT')", name="venue"),
        sa.CheckConstraint("period_type IN ('DATE','TIME')", name="period_type"),
        sa.CheckConstraint(
            "(period_type = 'DATE' AND time_bucket = '')"
            " OR (period_type = 'TIME' AND time_bucket ~ '^[0-2][0-9][0-5][0-9][0-5][0-9]$')",
            name="time_bucket_matches_period",
        ),
        sa.CheckConstraint(
            "basis = CASE WHEN period_type = 'TIME' THEN 'provisional' ELSE 'daily' END",
            name="basis_matches_period",
        ),
        sa.CheckConstraint("revision_seq >= 1", name="revision_seq_positive"),
        sa.CheckConstraint("amount_unit = 'KRW'", name="amount_unit"),
        sa.CheckConstraint("length(payload_sha256) = 64", name="payload_sha256_length"),
        sa.CheckConstraint(
            "arb_buy_amount - arb_sell_amount = arb_net_amount",
            name="arbitrage_net_consistent",
        ),
        sa.CheckConstraint(
            "nonarb_buy_amount - nonarb_sell_amount = nonarb_net_amount",
            name="nonarbitrage_net_consistent",
        ),
        sa.CheckConstraint(
            "total_buy_amount - total_sell_amount = total_net_amount",
            name="total_net_consistent",
        ),
    )
    # expand-contract: contract-step 8035
    for statement in GUARD_DDL:
        op.execute(statement)
    # Stage-4 role may not exist in development or CI databases.
    op.execute(
        f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON {TABLE} TO at_app; END IF; END $$"""
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE"))
    count = connection.execute(
        sa.text(f"SELECT count(*) FROM public.{TABLE}")
    ).scalar_one()
    if count:
        raise RuntimeError(f"refusing to downgrade: {TABLE} contains records")
    op.execute(f"DROP TRIGGER trg_{TABLE}_no_truncate ON {TABLE}")
    op.execute(f"DROP TRIGGER trg_{TABLE}_insert_only ON {TABLE}")
    op.drop_table(TABLE)
    op.execute(f"DROP FUNCTION public.{GUARD_FUNCTION}()")

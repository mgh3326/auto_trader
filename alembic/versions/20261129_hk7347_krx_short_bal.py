"""Add the append-only KRX short-balance research table (hk 7347).

Rows come from one operator-extracted KRX MDCSTAT30501 file. Every row is a
backfill with a provisional availability rule (see the model docstring), so the
table carries that marker explicitly.
"""

# expand-contract: contract-step 7347

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261129_hk7347_krx_short_bal"
down_revision: str | Sequence[str] | None = "20261129_hk7303_squeeze_v4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kr_krx_short_balance_daily"
_GUARD_FUNCTION = "kr_krx_short_balance_reject_mutation"
_SOURCE = "krx_mdcstat30501_operator_extract"
_BASIS = "inferred_t_plus_2_sessions"


def _guard_ddl() -> tuple[str, ...]:
    """Insert-only guard, read by the schema bootstrap as well as by upgrade()."""
    return (
        f"""CREATE OR REPLACE FUNCTION public.{_GUARD_FUNCTION}()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$""",
        f"DROP TRIGGER IF EXISTS trg_{_TABLE}_insert_only ON {_TABLE}",
        f"CREATE TRIGGER trg_{_TABLE}_insert_only BEFORE UPDATE OR DELETE ON {_TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION public.{_GUARD_FUNCTION}()",
        f"DROP TRIGGER IF EXISTS trg_{_TABLE}_no_truncate ON {_TABLE}",
        f"CREATE TRIGGER trg_{_TABLE}_no_truncate BEFORE TRUNCATE ON {_TABLE} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION public.{_GUARD_FUNCTION}()",
    )


GUARD_DDL: tuple[str, ...] = _guard_ddl()


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("market", sa.String(6), nullable=False),
        sa.Column("symbol", sa.String(6), nullable=False),
        sa.Column("balance_quantity", sa.Numeric(), nullable=False),
        sa.Column("listed_shares", sa.Numeric(), nullable=False),
        sa.Column("balance_amount", sa.Numeric(), nullable=False),
        sa.Column("market_cap", sa.Numeric(), nullable=False),
        sa.Column("balance_ratio_pct", sa.Numeric(), nullable=False),
        sa.Column("available_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("available_at_basis", sa.String(40), nullable=False),
        sa.Column("backfilled", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(60), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("trade_date", "market", "symbol"),
        sa.CheckConstraint("market IN ('KOSPI', 'KOSDAQ')", name="market_known"),
        sa.CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
        sa.CheckConstraint(
            "balance_quantity >= 0 AND listed_shares >= 0 AND balance_amount >= 0 "
            "AND market_cap >= 0 AND balance_ratio_pct >= 0",
            name="values_non_negative",
        ),
        sa.CheckConstraint(
            f"available_at_basis = '{_BASIS}'", name="available_at_basis_known"
        ),
        sa.CheckConstraint("backfilled", name="backfilled_true"),
        sa.CheckConstraint(f"source = '{_SOURCE}'", name="source_known"),
        sa.CheckConstraint(
            "source_sha256 ~ '^[0-9a-f]{64}$'", name="source_sha256_format"
        ),
    )
    op.create_index(
        "ix_kr_krx_short_balance_daily_symbol_trade_date",
        _TABLE,
        ["symbol", "trade_date"],
    )
    # expand-contract: contract-step 7347
    for statement in GUARD_DDL:
        op.execute(statement)
    # Stage-4 role may not exist in development or CI databases.
    # expand-contract: contract-step 7347
    op.execute(
        f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON {_TABLE} TO at_app; END IF; END $$"""
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"LOCK TABLE public.{_TABLE} IN ACCESS EXCLUSIVE MODE"))
    count = connection.execute(
        sa.text(f"SELECT count(*) FROM public.{_TABLE}")
    ).scalar_one()
    if count:
        raise RuntimeError(f"refusing to downgrade: {_TABLE} contains records")
    # expand-contract: contract-step 7347
    op.execute(f"DROP TRIGGER trg_{_TABLE}_no_truncate ON {_TABLE}")
    # expand-contract: contract-step 7347
    op.execute(f"DROP TRIGGER trg_{_TABLE}_insert_only ON {_TABLE}")
    # expand-contract: contract-step 7347
    op.drop_index("ix_kr_krx_short_balance_daily_symbol_trade_date", table_name=_TABLE)
    # expand-contract: contract-step 7347
    op.drop_table(_TABLE)
    # expand-contract: contract-step 7347
    op.execute(f"DROP FUNCTION public.{_GUARD_FUNCTION}()")

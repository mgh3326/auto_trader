"""Add append-only KRX daily short-selling cross-section (hk 7302)."""

# expand-contract: contract-step 7302

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7302_krx_short"
down_revision: str | Sequence[str] | None = "20261129_hk7266_squeeze_timing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "krx_short_daily"
TRIGGER_FUNCTION = "krx_short_daily_reject_mutation"

# Idempotent guard DDL. The test schema bootstrap reads this tuple (one source).
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_insert_only ON {TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_insert_only BEFORE UPDATE OR DELETE ON {TABLE} "
    f"FOR EACH ROW EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON {TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_no_truncate BEFORE TRUNCATE ON {TABLE} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
)
# Stage-4 role may not exist in development or CI databases.
GRANT_DDL = (
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON {TABLE} TO at_app; END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("symbol", sa.String(6), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("name", sa.String(80), nullable=True),
        sa.Column("secugrp_nm", sa.String(40), nullable=True),
        sa.Column("cvsrtsell_trdvol", sa.Numeric(), nullable=True),
        sa.Column("uptick_appl_trdvol", sa.Numeric(), nullable=True),
        sa.Column("uptick_excpt_trdvol", sa.Numeric(), nullable=True),
        sa.Column("acc_trdvol", sa.Numeric(), nullable=True),
        sa.Column("trdvol_wt", sa.Numeric(), nullable=True),
        sa.Column("cvsrtsell_trdval", sa.Numeric(), nullable=True),
        sa.Column("uptick_appl_trdval", sa.Numeric(), nullable=True),
        sa.Column("uptick_excpt_trdval", sa.Numeric(), nullable=True),
        sa.Column("acc_trdval", sa.Numeric(), nullable=True),
        sa.Column("trdval_wt", sa.Numeric(), nullable=True),
        sa.Column(
            "field_reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("provider_observed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("provider_time_raw", sa.String(40), nullable=True),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "session_date"),
        sa.CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_short_code"),
        sa.CheckConstraint("market IN ('kospi','kosdaq')", name="market"),
        sa.CheckConstraint(
            "cvsrtsell_trdvol IS NULL OR cvsrtsell_trdvol >= 0",
            name="cvsrtsell_trdvol_nonnegative",
        ),
        sa.CheckConstraint(
            "acc_trdvol IS NULL OR acc_trdvol >= 0",
            name="acc_trdvol_nonnegative",
        ),
        sa.CheckConstraint(
            "cvsrtsell_trdval IS NULL OR cvsrtsell_trdval >= 0",
            name="cvsrtsell_trdval_nonnegative",
        ),
        sa.CheckConstraint(
            "acc_trdval IS NULL OR acc_trdval >= 0",
            name="acc_trdval_nonnegative",
        ),
    )
    # expand-contract: contract-step 7302
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7302
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE"))
    count = connection.execute(
        sa.text(f"SELECT count(*) FROM public.{TABLE}")
    ).scalar_one()
    if count:
        raise RuntimeError(f"refusing to downgrade: {TABLE} contains records")
    # expand-contract: contract-step 7302
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON {TABLE}")
    # expand-contract: contract-step 7302
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_insert_only ON {TABLE}")
    op.drop_table(TABLE)
    # expand-contract: contract-step 7302
    op.execute(f"DROP FUNCTION IF EXISTS public.{TRIGGER_FUNCTION}()")

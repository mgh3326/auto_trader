"""Record clean KRX official daily market-list completeness (hk 8270)."""

# expand-contract: contract-step 8270

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261203_hk8270_krx_completeness"
down_revision: str | Sequence[str] | None = "20261203_hk8236_activity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "krx_official_daily_market_completions"
TRIGGER_FUNCTION = "krx_official_daily_market_completions_reject_mutation"

GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_insert_only ON public.{TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_insert_only BEFORE UPDATE OR DELETE ON public.{TABLE} "
    f"FOR EACH ROW EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON public.{TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_no_truncate BEFORE TRUNCATE ON public.{TABLE} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
)
GRANT_DDL = (
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON public.{TABLE} TO at_app; END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("rejected_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint(
            "session_date", "market", "first_received_at", name=f"pk_{TABLE}"
        ),
        sa.CheckConstraint("market IN ('kospi','kosdaq')", name="market"),
        sa.CheckConstraint("row_count > 0", name="row_count_positive"),
        sa.CheckConstraint("rejected_count >= 0", name="rejected_count_nonnegative"),
        sa.CheckConstraint(
            "(first_received_at AT TIME ZONE 'Asia/Seoul')::date > session_date",
            name="received_after_session",
        ),
        schema="public",
    )
    # expand-contract: contract-step 8270
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 8270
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
    # expand-contract: contract-step 8270
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON public.{TABLE}")
    # expand-contract: contract-step 8270
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_insert_only ON public.{TABLE}")
    op.drop_table(TABLE, schema="public")
    # expand-contract: contract-step 8270
    op.execute(f"DROP FUNCTION IF EXISTS public.{TRIGGER_FUNCTION}()")

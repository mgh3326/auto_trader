"""Retain the first clean, next-date official price and market-cap version."""

import sqlalchemy as sa

from alembic import op

revision = "20261209_hk8623_krx_settled"
down_revision = "20261209_hk8615_kr_grades"
branch_labels = None
depends_on = None

TABLE = "krx_official_daily_settled"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("symbol", sa.String(6), primary_key=True),
        sa.Column("close_price", sa.Numeric()),
        sa.Column("market_cap", sa.Numeric()),
        sa.Column("listed_shares", sa.Numeric()),
        sa.Column("trade_value", sa.Numeric()),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["symbol", "session_date"],
            [
                "public.krx_official_daily.symbol",
                "public.krx_official_daily.session_date",
            ],
        ),
        sa.CheckConstraint(
            "(first_received_at AT TIME ZONE 'Asia/Seoul')::date > session_date",
            name="received_after_session",
        ),
        schema="public",
    )
    # expand-contract: contract-step 8623
    op.execute(f"""
        CREATE TRIGGER trg_{TABLE}_insert_only
        BEFORE UPDATE OR DELETE ON public.{TABLE}
        FOR EACH ROW EXECUTE FUNCTION public.krx_official_daily_reject_mutation()
    """)
    # expand-contract: contract-step 8623
    op.execute(f"""
        CREATE TRIGGER trg_{TABLE}_no_truncate BEFORE TRUNCATE ON public.{TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION public.krx_official_daily_reject_mutation()
    """)
    # expand-contract: contract-step 8623
    op.execute(f"""
        DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
          GRANT SELECT, INSERT ON public.{TABLE} TO at_app;
        END IF; END $$
    """)


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(
        sa.text(f"SELECT EXISTS (SELECT FROM public.{TABLE})")
    ).scalar_one():
        raise RuntimeError(f"refusing to downgrade: {TABLE} contains records")
    op.drop_table(TABLE, schema="public")

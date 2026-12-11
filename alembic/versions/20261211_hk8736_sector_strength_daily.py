"""Store append-only sector strength for each settled market session."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261211_hk8736_sector_daily"
down_revision = "20261211_hk8727_kr_on_demand"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sector_strength_daily",
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("input_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("market_view", postgresql.JSONB(), nullable=False),
        sa.Column("scoring_snapshot", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "market IN ('kr', 'us')", name="ck_sector_strength_daily_market"
        ),
        sa.PrimaryKeyConstraint("market", "session_date", "input_fingerprint"),
        schema="public",
    )
    op.create_table(
        "sector_strength_daily_publications",
        sa.Column("publication_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("input_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["market", "session_date", "input_fingerprint"],
            [
                "public.sector_strength_daily.market",
                "public.sector_strength_daily.session_date",
                "public.sector_strength_daily.input_fingerprint",
            ],
        ),
        schema="public",
    )
    op.create_index(
        "ix_sector_strength_daily_latest",
        "sector_strength_daily_publications",
        [
            "market",
            sa.text("session_date DESC"),
            sa.text("published_at DESC"),
            sa.text("publication_id DESC"),
        ],
        schema="public",
    )
    # expand-contract: contract-step 8736
    op.execute("""
        CREATE FUNCTION public.sector_strength_daily_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'sector strength daily is append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    # expand-contract: contract-step 8736
    op.execute("""
        CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
        ON public.sector_strength_daily FOR EACH STATEMENT
        EXECUTE FUNCTION public.sector_strength_daily_reject_mutation()
    """)
    # expand-contract: contract-step 8736
    op.execute("""
        CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
        ON public.sector_strength_daily_publications FOR EACH STATEMENT
        EXECUTE FUNCTION public.sector_strength_daily_reject_mutation()
    """)
    # expand-contract: contract-step 8736
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON public.sector_strength_daily,
                    public.sector_strength_daily_publications TO at_app;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.drop_table("sector_strength_daily_publications", schema="public")
    op.drop_table("sector_strength_daily", schema="public")
    op.execute("DROP FUNCTION public.sector_strength_daily_reject_mutation()")

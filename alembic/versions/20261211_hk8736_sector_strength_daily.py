"""Store append-only sector strength for each settled market session."""

from alembic import op

revision = "20261211_hk8736_sector_daily"
down_revision = "20261211_hk8724_market_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.sector_strength_daily (
            market TEXT NOT NULL CHECK (market IN ('kr', 'us')),
            session_date DATE NOT NULL,
            input_fingerprint JSONB NOT NULL,
            computed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            market_view JSONB NOT NULL,
            scoring_snapshot JSONB NOT NULL,
            PRIMARY KEY (market, session_date, input_fingerprint)
        )
    """)
    op.execute("""
        CREATE INDEX ix_sector_strength_daily_latest
        ON public.sector_strength_daily (market, session_date DESC, computed_at DESC)
    """)
    op.execute("""
        CREATE FUNCTION public.sector_strength_daily_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'sector strength daily is append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
        ON public.sector_strength_daily FOR EACH STATEMENT
        EXECUTE FUNCTION public.sector_strength_daily_reject_mutation()
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON public.sector_strength_daily TO at_app;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("DROP TABLE public.sector_strength_daily")
    op.execute("DROP FUNCTION public.sector_strength_daily_reject_mutation()")

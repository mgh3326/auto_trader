"""Preserve daily indicator precision and calculation input identity (hk 8739)."""

from alembic import op

revision = "20261211_hk8739_ind_numeric"
down_revision = "20261211_hk8738_daily_indicators"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 8739
    op.execute("""
        ALTER TABLE public.daily_indicators
            ALTER COLUMN close TYPE numeric,
            ALTER COLUMN rsi14 TYPE numeric,
            ALTER COLUMN sma20 TYPE numeric,
            ALTER COLUMN sma60 TYPE numeric,
            ALTER COLUMN sma120 TYPE numeric,
            ALTER COLUMN sma200 TYPE numeric,
            ALTER COLUMN high52 TYPE numeric,
            ALTER COLUMN low52 TYPE numeric,
            ALTER COLUMN atr14 TYPE numeric,
            ALTER COLUMN return_1w TYPE numeric,
            ALTER COLUMN return_1m TYPE numeric,
            ALTER COLUMN return_3m TYPE numeric,
            ALTER COLUMN return_6m TYPE numeric,
            ALTER COLUMN return_1y TYPE numeric,
            ALTER COLUMN median_turnover20 TYPE numeric,
            ALTER COLUMN volume_ratio20 TYPE numeric,
            ADD COLUMN rsi_input_fingerprint text,
            ADD COLUMN atr_input_fingerprint text
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.daily_indicators IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.daily_indicators WHERE definition_version >= 2) THEN
                RAISE EXCEPTION 'numeric daily indicator snapshots exist';
            END IF;
        END;
        $$;
    """)
    op.execute("""
        ALTER TABLE public.daily_indicators
            ALTER COLUMN close TYPE double precision,
            ALTER COLUMN rsi14 TYPE double precision,
            ALTER COLUMN sma20 TYPE double precision,
            ALTER COLUMN sma60 TYPE double precision,
            ALTER COLUMN sma120 TYPE double precision,
            ALTER COLUMN sma200 TYPE double precision,
            ALTER COLUMN high52 TYPE double precision,
            ALTER COLUMN low52 TYPE double precision,
            ALTER COLUMN atr14 TYPE double precision,
            ALTER COLUMN return_1w TYPE double precision,
            ALTER COLUMN return_1m TYPE double precision,
            ALTER COLUMN return_3m TYPE double precision,
            ALTER COLUMN return_6m TYPE double precision,
            ALTER COLUMN return_1y TYPE double precision,
            ALTER COLUMN median_turnover20 TYPE double precision,
            ALTER COLUMN volume_ratio20 TYPE double precision,
            DROP COLUMN rsi_input_fingerprint,
            DROP COLUMN atr_input_fingerprint
    """)

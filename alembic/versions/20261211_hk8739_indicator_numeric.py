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
            ADD COLUMN close_numeric numeric,
            ADD COLUMN rsi14_numeric numeric,
            ADD COLUMN sma20_numeric numeric,
            ADD COLUMN sma60_numeric numeric,
            ADD COLUMN sma120_numeric numeric,
            ADD COLUMN sma200_numeric numeric,
            ADD COLUMN high52_numeric numeric,
            ADD COLUMN low52_numeric numeric,
            ADD COLUMN atr14_numeric numeric,
            ADD COLUMN return_1w_numeric numeric,
            ADD COLUMN return_1m_numeric numeric,
            ADD COLUMN return_3m_numeric numeric,
            ADD COLUMN return_6m_numeric numeric,
            ADD COLUMN return_1y_numeric numeric,
            ADD COLUMN median_turnover20_numeric numeric,
            ADD COLUMN volume_ratio20_numeric numeric,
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
            DROP COLUMN close_numeric,
            DROP COLUMN rsi14_numeric,
            DROP COLUMN sma20_numeric,
            DROP COLUMN sma60_numeric,
            DROP COLUMN sma120_numeric,
            DROP COLUMN sma200_numeric,
            DROP COLUMN high52_numeric,
            DROP COLUMN low52_numeric,
            DROP COLUMN atr14_numeric,
            DROP COLUMN return_1w_numeric,
            DROP COLUMN return_1m_numeric,
            DROP COLUMN return_3m_numeric,
            DROP COLUMN return_6m_numeric,
            DROP COLUMN return_1y_numeric,
            DROP COLUMN median_turnover20_numeric,
            DROP COLUMN volume_ratio20_numeric,
            DROP COLUMN rsi_input_fingerprint,
            DROP COLUMN atr_input_fingerprint
    """)

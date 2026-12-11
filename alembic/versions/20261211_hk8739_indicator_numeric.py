"""Preserve daily indicator precision and calculation input identity (hk 8739)."""

from alembic import op

revision = "20261211_hk8739_ind_numeric"
down_revision = "20261211_hk8738_daily_indicators"
branch_labels = None
depends_on = None

_VALUES = (
    "close",
    "rsi14",
    "sma20",
    "sma60",
    "sma120",
    "sma200",
    "high52",
    "low52",
    "atr14",
    "return_1w",
    "return_1m",
    "return_3m",
    "return_6m",
    "return_1y",
    "median_turnover20",
    "volume_ratio20",
)


def upgrade() -> None:
    # expand-contract: contract-step 8739
    op.execute(
        "ALTER TABLE public.daily_indicators "
        + ", ".join(
            [
                *(f"ALTER COLUMN {column} TYPE numeric" for column in _VALUES),
                "ADD COLUMN rsi_input_fingerprint text",
                "ADD COLUMN atr_input_fingerprint text",
            ]
        )
    )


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
    op.execute(
        "ALTER TABLE public.daily_indicators "
        + ", ".join(
            [
                *(f"ALTER COLUMN {column} TYPE double precision" for column in _VALUES),
                "DROP COLUMN rsi_input_fingerprint",
                "DROP COLUMN atr_input_fingerprint",
            ]
        )
    )

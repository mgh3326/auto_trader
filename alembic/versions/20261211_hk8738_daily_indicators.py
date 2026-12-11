"""Store versioned settled daily indicators (hk 8738)."""

from alembic import op

revision = "20261211_hk8738_daily_indicators"
down_revision = "20261211_hk8727_kr_on_demand"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 8738
    op.execute("""
        CREATE TABLE public.daily_indicators (
            market text NOT NULL CHECK (market IN ('kr', 'us')),
            symbol text NOT NULL,
            venue text NOT NULL CHECK (market <> 'kr' OR venue = 'KRX'),
            session_date date NOT NULL,
            definition_version integer NOT NULL,
            input_fingerprint text NOT NULL,
            latest_ingested_at timestamptz NOT NULL,
            first_input_at timestamptz NOT NULL,
            input_receipts jsonb NOT NULL,
            computed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            close double precision,
            rsi14 double precision,
            sma20 double precision,
            sma60 double precision,
            sma120 double precision,
            sma200 double precision,
            high52 double precision,
            low52 double precision,
            days_since_high52 integer,
            days_since_low52 integer,
            atr14 double precision,
            return_1w double precision,
            return_1m double precision,
            return_3m double precision,
            return_6m double precision,
            return_1y double precision,
            median_turnover20 double precision,
            volume_ratio20 double precision,
            bars_used integer NOT NULL CHECK (bars_used > 0),
            missing_reasons jsonb NOT NULL,
            PRIMARY KEY (
                market, symbol, venue, session_date, definition_version, input_fingerprint
            )
        )
    """)
    # expand-contract: contract-step 8738
    op.execute("""
        CREATE INDEX ix_daily_indicators_pit ON public.daily_indicators
            (market, symbol, definition_version, venue, session_date DESC, computed_at DESC)
    """)
    # expand-contract: contract-step 8738
    op.execute("""
        CREATE FUNCTION public.reject_daily_indicators_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'daily_indicators is append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8738
    op.execute("""
        CREATE TRIGGER daily_indicators_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.daily_indicators
        FOR EACH STATEMENT EXECUTE FUNCTION public.reject_daily_indicators_mutation()
    """)
    # expand-contract: contract-step 8738
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON public.daily_indicators TO at_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT SELECT ON public.daily_indicators TO at_factortrail_reader;
            END IF;
        END;
        $$;
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.daily_indicators IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.daily_indicators) THEN
                RAISE EXCEPTION 'daily indicator snapshots exist';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TABLE public.daily_indicators")
    op.execute("DROP FUNCTION public.reject_daily_indicators_mutation()")

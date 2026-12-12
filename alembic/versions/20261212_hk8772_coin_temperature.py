"""Add append-only Upbit KRW market temperature and ticker snapshots (hk 8772)."""

from alembic import op

revision = "20261212_hk8772_coin_temp"
down_revision = "20261211_hk8730_fin_data"
branch_labels = None
depends_on = None


def _append_only(name: str) -> None:
    op.execute(f"""
        CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE ON public.{name}
        FOR EACH STATEMENT EXECUTE FUNCTION public.kr_market_snapshot_reject_mutation()
    """)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.crypto_market_temperature (
            session_date date NOT NULL,
            definition_version text NOT NULL,
            long_trend double precision CHECK (long_trend BETWEEN 0 AND 100),
            short_trend double precision CHECK (short_trend BETWEEN 0 AND 100),
            rising_share double precision CHECK (rising_share BETWEEN 0 AND 100),
            near_high double precision CHECK (near_high BETWEEN 0 AND 100),
            overheat_minus_oversold double precision CHECK (overheat_minus_oversold BETWEEN -100 AND 100),
            counts jsonb NOT NULL CHECK (jsonb_typeof(counts) = 'object'),
            composite double precision CHECK (composite BETWEEN -10 AND 110),
            composite_basis text NOT NULL,
            computed_at timestamptz NOT NULL,
            input_basis_at timestamptz NOT NULL,
            PRIMARY KEY (session_date, definition_version)
        )
    """)
    op.execute("""
        CREATE TABLE public.upbit_market_snapshots (
            snapshot_id uuid PRIMARY KEY,
            first_received_at timestamptz,
            published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            market_status jsonb NOT NULL
        )
    """)
    op.execute("""CREATE INDEX ix_upbit_market_snapshots_latest
        ON public.upbit_market_snapshots (published_at DESC, snapshot_id DESC)""")
    op.execute("""
        CREATE TABLE public.upbit_market_snapshot_rows (
            snapshot_id uuid NOT NULL REFERENCES public.upbit_market_snapshots(snapshot_id),
            market text NOT NULL CHECK (market ~ '^KRW-[A-Z0-9]+$'),
            korean_name text NOT NULL,
            english_name text NOT NULL,
            trade_price numeric NOT NULL,
            signed_change_rate numeric NOT NULL,
            acc_trade_price_24h numeric NOT NULL,
            acc_trade_volume_24h numeric NOT NULL,
            provider_time timestamptz NOT NULL,
            first_received_at timestamptz NOT NULL,
            PRIMARY KEY (snapshot_id, market)
        )
    """)
    op.execute("""
        CREATE FUNCTION public.coin_temperature_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'coin market records are append-only'
                USING ERRCODE = 'restrict_violation';
        END; $$
    """)
    for table in ("crypto_market_temperature", "upbit_market_snapshots", "upbit_market_snapshot_rows"):
        op.execute(f"""CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
            ON public.{table} FOR EACH STATEMENT
            EXECUTE FUNCTION public.coin_temperature_reject_mutation()""")
        op.execute(f"ALTER TABLE public.{table} ENABLE ALWAYS TRIGGER reject_mutation")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
            GRANT SELECT, INSERT ON public.crypto_market_temperature,
              public.upbit_market_snapshots, public.upbit_market_snapshot_rows TO at_app;
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader')
             AND EXISTS (SELECT FROM pg_roles WHERE rolname = 'factortrail_board_login') THEN
            GRANT SELECT ON public.crypto_market_temperature,
              public.upbit_market_snapshots, public.upbit_market_snapshot_rows TO at_factortrail_reader;
          ELSE
            RAISE WARNING 'coin market reader grants skipped: group or login absent';
          END IF;
        END; $$
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.crypto_market_temperature, public.upbit_market_snapshots, public.upbit_market_snapshot_rows IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM public.crypto_market_temperature)
          OR EXISTS (SELECT FROM public.upbit_market_snapshots)
        THEN RAISE EXCEPTION 'coin market records exist'; END IF;
      END; $$""")
    for table in ("upbit_market_snapshot_rows", "upbit_market_snapshots", "crypto_market_temperature"):
        op.execute(f"DROP TABLE public.{table}")
    op.execute("DROP FUNCTION public.coin_temperature_reject_mutation()")

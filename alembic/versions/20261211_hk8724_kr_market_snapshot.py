"""Append-only operational KR market snapshots (hk 8724)."""

# expand-contract: contract-step 8724

from alembic import op

revision = "20261211_hk8724_market_snapshot"
down_revision = "20261211_hk8674_receipt_idx"
branch_labels = None
depends_on = None

HEADER = "public.kr_market_snapshots"
ROWS = "public.kr_market_snapshot_rows"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {HEADER} (
            snapshot_id UUID PRIMARY KEY,
            first_received_at TIMESTAMPTZ,
            published_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            market_status JSONB NOT NULL
        )
    """)
    op.execute(f"""
        CREATE INDEX ix_kr_market_snapshots_latest ON {HEADER}
            (published_at DESC, snapshot_id DESC)
    """)
    op.execute(f"""
        CREATE TABLE {ROWS} (
            snapshot_id UUID NOT NULL REFERENCES {HEADER}(snapshot_id),
            market TEXT NOT NULL CHECK (market IN ('KOSPI', 'KOSDAQ')),
            symbol TEXT NOT NULL CHECK (symbol ~ '^[0-9A-Z]{{6}}$'),
            name TEXT NOT NULL,
            stock_end_type TEXT NOT NULL,
            price NUMERIC NOT NULL,
            price_change NUMERIC NOT NULL,
            change_rate_pct NUMERIC NOT NULL,
            accumulated_volume NUMERIC NOT NULL,
            accumulated_trading_value_krw NUMERIC NOT NULL,
            market_cap_krw NUMERIC NOT NULL,
            provider_time TIMESTAMPTZ NOT NULL,
            first_received_at TIMESTAMPTZ NOT NULL,
            previous_volume NUMERIC,
            PRIMARY KEY (snapshot_id, market, symbol)
        )
    """)
    op.execute("""
        CREATE FUNCTION public.kr_market_snapshot_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'KR market snapshots are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    for table in (HEADER, ROWS):
        op.execute(f"""
            CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
            ON {table} FOR EACH STATEMENT
            EXECUTE FUNCTION public.kr_market_snapshot_reject_mutation()
        """)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {HEADER}, {ROWS} TO at_app;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'factortrail_board_login'
            ) THEN
                GRANT SELECT ON {HEADER}, {ROWS} TO at_factortrail_reader;
            ELSE
                RAISE WARNING 'KR market snapshot reader grants skipped: group or login absent';
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {HEADER}, {ROWS} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {HEADER}) THEN
                RAISE EXCEPTION 'KR market snapshots exist';
            END IF;
        END;
        $$
    """)
    op.execute(f"DROP TABLE {ROWS}")
    op.execute(f"DROP TABLE {HEADER}")
    op.execute("DROP FUNCTION public.kr_market_snapshot_reject_mutation()")

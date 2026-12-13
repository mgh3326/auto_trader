"""hk 8924: append-only evidence from Binance live account trade reads."""

# expand-contract: contract-step 8924
from alembic import op

revision = "20261214_hk8924_binance_fills"
down_revision = "20261213_hk8910_ft_chart_grants"
branch_labels = None
depends_on = None

TABLE = "review.binance_live_fills"
FUNCTION = "review.binance_live_fills_reject_mutation"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {TABLE} (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            account_fingerprint text NOT NULL,
            product text NOT NULL CHECK (product IN ('spot', 'usdm')),
            symbol text NOT NULL,
            trade_id bigint NOT NULL,
            order_id bigint NOT NULL,
            client_order_id text,
            side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
            price numeric NOT NULL,
            qty numeric NOT NULL,
            quote_qty numeric NOT NULL,
            commission numeric NOT NULL,
            commission_asset text NOT NULL,
            is_maker boolean NOT NULL,
            realized_pnl numeric,
            position_side text,
            trade_time timestamptz NOT NULL,
            first_received_at timestamptz NOT NULL,
            origin text NOT NULL CHECK (origin IN ('p4', 'manual', 'unknown')),
            raw_sha256 text NOT NULL,
            UNIQUE (account_fingerprint, product, symbol, trade_id),
            CHECK (
                (product = 'spot' AND realized_pnl IS NULL AND position_side IS NULL)
                OR (product = 'usdm' AND realized_pnl IS NOT NULL
                    AND position_side IS NOT NULL
                    AND position_side IN ('BOTH', 'LONG', 'SHORT'))
            )
        )
    """)
    op.execute(f"CREATE INDEX ix_binance_live_fills_time ON {TABLE} (trade_time)")
    op.execute(f"""
        CREATE FUNCTION {FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$
    """)
    op.execute(f"""
        CREATE TRIGGER binance_live_fills_no_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION {FUNCTION}()
    """)
    op.execute(f"""
        ALTER TABLE {TABLE} ENABLE ALWAYS TRIGGER binance_live_fills_no_mutation
    """)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT USAGE ON SCHEMA review TO at_app;
                GRANT SELECT, INSERT ON TABLE {TABLE} TO at_app;
                GRANT USAGE, SELECT ON SEQUENCE review.binance_live_fills_id_seq TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader')
               AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'factortrail_board_login')
            THEN
                GRANT SELECT ON TABLE {TABLE} TO at_factortrail_reader;
            ELSE
                RAISE WARNING 'Binance live fills reader grant skipped: group or login is absent';
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM {TABLE}) THEN
                RAISE EXCEPTION 'refusing to downgrade: Binance live fills exist'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
    """)
    op.drop_table("binance_live_fills", schema="review")
    op.execute(f"DROP FUNCTION {FUNCTION}()")

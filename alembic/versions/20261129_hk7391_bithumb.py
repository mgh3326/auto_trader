"""Add append-only Bithumb market and private research observations."""

# expand-contract: contract-step 7391

from alembic import op

revision = "20261129_hk7391_bithumb"
down_revision = "20261129_hk7314_mock_signal"
branch_labels = None
depends_on = None

_TABLES = {
    "bithumb_market_observations": "'orderbook', 'trade', 'candle_1m', 'virtual_asset_warning', 'market_warning'",
    "bithumb_private_observations": "'accounts', 'wallet_status', 'orders_chance', 'myOrder', 'myAsset'",
}


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION research.bithumb_reject_observation_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Bithumb research observations are append-only';
        END;
        $$;
    """)
    for table, kinds in _TABLES.items():
        op.execute(f"""
            CREATE TABLE research.{table} (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                kind text NOT NULL CHECK (kind IN ({kinds})),
                market text,
                provider_time timestamptz,
                first_received_at timestamptz NOT NULL,
                payload jsonb NOT NULL,
                dedupe_key text UNIQUE
            );
        """)
        op.execute(f"""
            CREATE INDEX {table}_pit_idx
            ON research.{table} (kind, market, first_received_at, id);
        """)
        op.execute(f"""
            CREATE TRIGGER reject_mutation
            BEFORE UPDATE OR DELETE OR TRUNCATE ON research.{table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION research.bithumb_reject_observation_mutation();
        """)
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                    GRANT SELECT, INSERT ON research.{table} TO at_app;
                    GRANT USAGE ON SEQUENCE research.{table}_id_seq TO at_app;
                END IF;
            END;
            $$;
        """)


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"LOCK TABLE research.{table} IN ACCESS EXCLUSIVE MODE")
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM research.{table}) THEN
                    RAISE EXCEPTION 'Bithumb research observations exist';
                END IF;
            END;
            $$;
        """)
        op.drop_table(table, schema="research")
    op.execute("DROP FUNCTION research.bithumb_reject_observation_mutation()")

"""Store append-only KR expected-execution observations."""

# expand-contract: contract-step 7543
from alembic import op

revision = "20261130_hk7543_auction_obs"
down_revision = "20261130_hk7464_level_plans"
branch_labels = None
depends_on = None

TABLE = "research.kr_auction_observations"
GUARD = "research.kr_auction_observations_reject_mutation"
OPTIONAL_FIELDS = (
    "provider_time_raw",
    "provider_time_utc",
    "expected_price",
    "expected_qty",
    "expected_change_pct",
    "best_bid_price",
    "best_bid_qty",
    "best_ask_price",
    "best_ask_qty",
)


def upgrade() -> None:
    reason_checks = ",\n".join(
        f"CHECK ({field} IS NOT NULL OR "
        f"COALESCE(jsonb_typeof(field_reasons->'{field}') = 'string' "
        f"AND field_reasons->>'{field}' <> '', false))"
        for field in OPTIONAL_FIELDS
    )
    op.execute(f"""
        CREATE TABLE {TABLE} (
            symbol text NOT NULL CHECK (symbol ~ '^[0-9A-Z]{{6}}$'),
            session_date date NOT NULL,
            phase text NOT NULL CHECK (phase IN ('open_auction', 'close_auction', 'other')),
            venue text NOT NULL CHECK (venue IN ('KRX', 'NXT')),
            source text NOT NULL CHECK (source = 'KIS'),
            tr_id text NOT NULL,
            frame_sha256 text NOT NULL CHECK (frame_sha256 ~ '^[0-9a-f]{{64}}$'),
            provider_time_raw text,
            provider_time_utc timestamptz,
            first_received_at timestamptz NOT NULL,
            expected_price numeric,
            expected_qty numeric,
            expected_change_pct numeric,
            best_bid_price numeric,
            best_bid_qty numeric,
            best_ask_price numeric,
            best_ask_qty numeric,
            batch_id text NOT NULL CHECK (batch_id ~ '^[A-Za-z0-9._:-]{{1,100}}$'),
            field_reasons jsonb NOT NULL CHECK (jsonb_typeof(field_reasons) = 'object'),
            PRIMARY KEY (symbol, session_date, phase, venue, tr_id, frame_sha256),
            CHECK ((tr_id = 'H0STANC0' AND venue = 'KRX')
                OR (tr_id = 'H0NXANC0' AND venue = 'NXT')),
            CHECK (provider_time_utc IS NULL OR provider_time_raw IS NOT NULL),
            {reason_checks}
        );
    """)
    op.execute(f"""
        CREATE FUNCTION {GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER trg_kr_auction_observations_insert_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION {GUARD}();
    """)
    op.execute(
        f"ALTER TABLE {TABLE} ENABLE ALWAYS TRIGGER trg_kr_auction_observations_insert_only"
    )
    op.execute(f"REVOKE ALL ON TABLE {TABLE} FROM PUBLIC")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                REVOKE ALL ON TABLE {TABLE} FROM at_app;
                GRANT SELECT ON TABLE {TABLE} TO at_app;
            END IF;
            -- hk 7488's grant replay cannot reach this table, so the same
            -- warning repeats here and the writer contract replays this block.
            IF NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer'
            ) THEN
                RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent';
            ELSE
                REVOKE ALL ON TABLE {TABLE} FROM at_marketdata_writer;
                GRANT SELECT, INSERT ON TABLE {TABLE} TO at_marketdata_writer;
            END IF;
        END;
        $$;
    """)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {TABLE}) THEN
                RAISE EXCEPTION 'Refusing to drop nonempty {TABLE}';
            END IF;
        END;
        $$;
    """)
    op.execute(f"DROP TABLE {TABLE}")
    op.execute(f"DROP FUNCTION {GUARD}()")

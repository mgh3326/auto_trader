"""Add append-only mock signal records and account events."""

# expand-contract: contract-step 7314

from alembic import op

revision = "20261129_hk7314_mock_signal"
down_revision = "20261129_hk5421_sleeve_kiwoom_us"
branch_labels = None
depends_on = None

_TABLES = ("mock_fanout_signals", "mock_fanout_terms", "mock_fanout_events")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE review.mock_fanout_signals (
            signal_id uuid PRIMARY KEY,
            product text NOT NULL CHECK (product IN ('kr_equity', 'us_equity', 'crypto')),
            session_name text NOT NULL,
            symbol text NOT NULL,
            side text NOT NULL CHECK (side IN ('buy', 'sell', 'short', 'cover')),
            strategy text NOT NULL CHECK (btrim(strategy) <> ''),
            reference_price numeric NOT NULL
                CHECK (reference_price > 0 AND reference_price < 'Infinity'::numeric),
            observed_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE review.mock_fanout_terms (
            signal_id uuid PRIMARY KEY REFERENCES review.mock_fanout_signals (signal_id),
            quantity bigint NOT NULL CHECK (quantity > 0),
            limit_price numeric NOT NULL
                CHECK (limit_price > 0 AND limit_price < 'Infinity'::numeric)
        )
    """)
    op.execute("""
        CREATE TABLE review.mock_fanout_events (
            signal_id uuid NOT NULL REFERENCES review.mock_fanout_signals (signal_id),
            route text NOT NULL CHECK (route IN (
                'alpaca_paper', 'alpaca_paper_crypto', 'binance_spot_demo', 'binance_futures_demo',
                'kiwoom_mock_kr', 'kiwoom_mock_us', 'kis_mock', 'nh_mock'
            )),
            account_ref text NOT NULL,
            phase text NOT NULL CHECK (phase IN ('shadow', 'claimed', 'result')),
            state text NOT NULL CHECK (state IN (
                'batch_runner_only', 'unsupported_product', 'unsupported_side',
                'unsupported_session', 'outside_regular_session', 'invalid_symbol',
                'mock_gate_disabled', 'mock_account_unconfigured', 'pending',
                'accepted', 'rejected', 'not_submitted', 'canceled', 'cancelled',
                'filled', 'partially_filled', 'uncertain'
            )),
            native_key text,
            lookup_keys text[],
            reason_code text CHECK (reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (signal_id, route, account_ref, phase)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX mock_fanout_one_claim_per_route
        ON review.mock_fanout_events (signal_id, route)
        WHERE phase = 'claimed'
    """)
    op.execute("""
        CREATE UNIQUE INDEX mock_fanout_native_binding
        ON review.mock_fanout_events (route, account_ref, native_key)
        WHERE native_key IS NOT NULL
    """)
    op.execute("""
        CREATE FUNCTION review.reject_mock_fanout_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    for table in _TABLES:
        op.execute(f"""
            CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE
            ON review.{table} FOR EACH ROW
            EXECUTE FUNCTION review.reject_mock_fanout_mutation()
        """)
        op.execute(f"""
            CREATE TRIGGER reject_truncate BEFORE TRUNCATE
            ON review.{table} FOR EACH STATEMENT
            EXECUTE FUNCTION review.reject_mock_fanout_mutation()
        """)
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                    GRANT SELECT, INSERT ON review.{table} TO at_app;
                END IF;
            END;
            $$
        """)


def downgrade() -> None:
    # Hold locks until the migration ends so the emptiness check fences inserts.
    op.execute("""
        LOCK TABLE review.mock_fanout_events, review.mock_fanout_terms,
                   review.mock_fanout_signals IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.mock_fanout_events)
               OR EXISTS (SELECT FROM review.mock_fanout_terms)
               OR EXISTS (SELECT FROM review.mock_fanout_signals) THEN
                RAISE EXCEPTION 'Cannot downgrade populated mock fan-out tables'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END;
        $$
    """)
    for table in reversed(_TABLES):
        op.drop_table(table, schema="review")
    op.execute("DROP FUNCTION review.reject_mock_fanout_mutation()")

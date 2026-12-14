"""Add the append-only Binance spot manual pilot journal."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261214_hk8926_spot_pilot"
down_revision = "20261214_hk8717_table_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "binance_spot_pilot_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("event_key", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("request_id", sa.String(64)),
        sa.Column("symbol", sa.String(16)),
        sa.Column("side", sa.String(4)),
        sa.Column("origin", sa.String(8)),
        sa.Column("time_in_force", sa.String(3)),
        sa.Column("limit_price", sa.Numeric(38, 18)),
        sa.Column("quantity", sa.Numeric(38, 18)),
        sa.Column("rationale", sa.Text()),
        sa.Column("line_ref", sa.Text()),
        sa.Column("line_price", sa.Numeric(38, 18)),
        sa.Column("trade_id", sa.String(64)),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "fingerprint ~ '^[a-f0-9]{64}$'", name="ck_binance_spot_pilot_fingerprint"
        ),
        sa.CheckConstraint(
            "event_key ~ '^[A-Za-z0-9_-]{1,36}$'", name="ck_binance_spot_pilot_key"
        ),
        sa.CheckConstraint(
            "kind IN ('claim', 'dispatch', 'outcome', 'observation', 'fill', "
            "'cancel_claim', 'cancel_dispatch', 'cancel_outcome', 'kill_pending', 'kill')",
            name="ck_binance_spot_pilot_kind",
        ),
        sa.CheckConstraint(
            "kind NOT IN ('claim', 'cancel_claim') OR "
            "(request_id IS NOT NULL AND request_id ~ '^[A-Za-z0-9_-]{1,64}$')",
            name="ck_binance_spot_pilot_request",
        ),
        sa.CheckConstraint(
            "kind <> 'claim' OR ("
            "symbol IS NOT NULL AND symbol IN "
            "('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT') AND "
            "side IS NOT NULL AND side IN ('BUY','SELL') AND "
            "origin IS NOT NULL AND time_in_force IS NOT NULL AND "
            "limit_price IS NOT NULL AND limit_price > 0 AND "
            "quantity IS NOT NULL AND quantity > 0 AND limit_price * quantity <= 200 AND "
            "((origin = 'board' AND time_in_force = 'GTC' AND rationale IS NOT NULL "
            "AND length(btrim(rationale)) >= 10 AND line_ref IS NULL AND line_price IS NULL) OR "
            "(origin = 'fillwire' AND side = 'SELL' AND time_in_force = 'IOC' "
            "AND line_ref IS NOT NULL AND length(btrim(line_ref)) > 0 "
            "AND rationale IS NOT NULL AND length(btrim(rationale)) > 0 "
            "AND line_price IS NOT NULL AND line_price > 0 "
            "AND line_price NOT IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric))))",
            name="ck_binance_spot_pilot_claim_terms",
        ),
        sa.CheckConstraint(
            "kind <> 'fill' OR (symbol IS NOT NULL AND trade_id IS NOT NULL "
            "AND length(trade_id) > 0)",
            name="ck_binance_spot_pilot_fill_identity",
        ),
        schema="review",
    )
    op.create_index(
        "uq_binance_spot_pilot_once",
        "binance_spot_pilot_events",
        ["fingerprint", "event_key", "kind"],
        unique=True,
        schema="review",
        postgresql_where=sa.text(
            "kind IN ('claim','dispatch','outcome','cancel_claim',"
            "'cancel_dispatch','cancel_outcome')"
        ),
    )
    op.create_index(
        "uq_binance_spot_pilot_request",
        "binance_spot_pilot_events",
        ["fingerprint", "request_id"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind IN ('claim','cancel_claim')"),
    )
    op.create_index(
        "uq_binance_spot_pilot_trade",
        "binance_spot_pilot_events",
        ["fingerprint", "symbol", "trade_id"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind = 'fill'"),
    )
    # expand-contract: contract-step 8926
    op.execute("""
        CREATE FUNCTION review.reject_binance_spot_pilot_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Binance spot pilot journal is append-only';
        END;
        $$
    """)
    # expand-contract: contract-step 8926
    op.execute("""
        CREATE TRIGGER binance_spot_pilot_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.binance_spot_pilot_events
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_binance_spot_pilot_mutation()
    """)
    # Serialize P7 financial evidence with the cross-pilot watermark fence.
    # Kill rows do not change P&L and must not wait for another pilot's lock.
    # expand-contract: contract-step 8926
    op.execute("""
        CREATE FUNCTION review.binance_spot_pilot_lock_evidence() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.kind NOT IN ('kill', 'kill_pending') THEN
                PERFORM pg_advisory_xact_lock(7441001);
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # expand-contract: contract-step 8926
    op.execute("""
        CREATE TRIGGER binance_spot_pilot_global_evidence_lock
        BEFORE INSERT ON review.binance_spot_pilot_events
        FOR EACH ROW EXECUTE FUNCTION review.binance_spot_pilot_lock_evidence()
    """)
    # expand-contract: contract-step 8926
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.binance_spot_pilot_events TO at_app;
                GRANT USAGE, SELECT ON SEQUENCE review.binance_spot_pilot_events_id_seq TO at_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_factortrail_reader')
               AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'factortrail_board_login') THEN
                GRANT SELECT ON review.binance_spot_pilot_events TO at_factortrail_reader;
            END IF;
        END; $$
    """)


def downgrade() -> None:
    # expand-contract: contract-step 8926
    op.execute("LOCK TABLE review.binance_spot_pilot_events IN ACCESS EXCLUSIVE MODE")
    # expand-contract: contract-step 8926
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM review.binance_spot_pilot_events) THEN
                RAISE EXCEPTION 'Binance spot pilot journal contains evidence';
            END IF;
        END; $$
    """)
    # expand-contract: contract-step 8926
    op.execute("DROP TABLE review.binance_spot_pilot_events")
    # expand-contract: contract-step 8926
    op.execute("DROP FUNCTION review.binance_spot_pilot_lock_evidence()")
    # expand-contract: contract-step 8926
    op.execute("DROP FUNCTION review.reject_binance_spot_pilot_mutation()")

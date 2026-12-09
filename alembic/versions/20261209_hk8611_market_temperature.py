"""Add append-only KR market temperature snapshots (hk 8611)."""

from alembic import op

revision = "20261209_hk8611_market_temp"
down_revision = "20261209_hk8577_draft_skipped"

TABLE = "research.kr_market_temperature"


def upgrade() -> None:
    # expand-contract: expand-step 8611
    op.execute(f"""
        CREATE TABLE {TABLE} (
            session_date DATE NOT NULL,
            definition_version TEXT NOT NULL,
            long_trend DOUBLE PRECISION CHECK (long_trend BETWEEN 0 AND 100),
            short_trend DOUBLE PRECISION CHECK (short_trend BETWEEN 0 AND 100),
            rising_share DOUBLE PRECISION CHECK (rising_share BETWEEN 0 AND 100),
            near_high DOUBLE PRECISION CHECK (near_high BETWEEN 0 AND 100),
            overheat_minus_oversold DOUBLE PRECISION
                CHECK (overheat_minus_oversold BETWEEN -100 AND 100),
            counts JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object'),
            composite DOUBLE PRECISION CHECK (composite BETWEEN -10 AND 110),
            composite_basis TEXT NOT NULL,
            computed_at TIMESTAMPTZ NOT NULL,
            input_basis_at TIMESTAMPTZ NOT NULL,
            backfilled BOOLEAN NOT NULL,
            PRIMARY KEY (session_date, definition_version)
        )
    """)
    # expand-contract: expand-step 8611
    op.execute("""
        CREATE FUNCTION research.kr_market_temperature_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'kr_market_temperature is append-only';
        END;
        $$
    """)
    # Statement triggers also reject UPDATE or DELETE that matches zero rows.
    # expand-contract: expand-step 8611
    op.execute(f"""
        CREATE TRIGGER kr_market_temperature_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION research.kr_market_temperature_reject_mutation()
    """)
    # expand-contract: expand-step 8611
    op.execute(
        f"ALTER TABLE {TABLE} ENABLE ALWAYS TRIGGER kr_market_temperature_append_only"
    )
    # expand-contract: expand-step 8611
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT USAGE ON SCHEMA research TO at_app;
                GRANT SELECT, INSERT ON {TABLE} TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT USAGE ON SCHEMA research TO at_factortrail_reader;
                GRANT SELECT ON {TABLE} TO at_factortrail_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    connection = op.get_bind()
    connection.exec_driver_sql(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql(f"SELECT EXISTS (SELECT FROM {TABLE})").scalar_one():
        raise RuntimeError(f"refusing to downgrade: {TABLE} contains records")
    # expand-contract: contract-step 8611
    op.execute(f"DROP TABLE {TABLE}")
    # expand-contract: contract-step 8611
    op.execute("DROP FUNCTION research.kr_market_temperature_reject_mutation()")

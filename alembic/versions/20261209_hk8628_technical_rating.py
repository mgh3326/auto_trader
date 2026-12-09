"""Add append-only daily technical rating snapshots (hk 8628)."""

# expand-contract: contract-step 8628
from alembic import op

revision = "20261209_hk8628_tech_rating"
down_revision = "20261209_hk8639_retro_indexes"

TABLE = "research.technical_rating"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {TABLE} (
            market TEXT NOT NULL CHECK (market IN ('kr', 'us')),
            symbol TEXT NOT NULL,
            listing TEXT NOT NULL CHECK (market <> 'kr' OR listing = 'KRX'),
            session_date DATE NOT NULL,
            definition_version TEXT NOT NULL,
            input_basis_at TIMESTAMPTZ NOT NULL,
            computed_at TIMESTAMPTZ NOT NULL CHECK (computed_at >= input_basis_at),
            rating_all DOUBLE PRECISION CHECK (rating_all BETWEEN -1 AND 1),
            rating_ma DOUBLE PRECISION CHECK (rating_ma BETWEEN -1 AND 1),
            rating_other DOUBLE PRECISION CHECK (rating_other BETWEEN -1 AND 1),
            votes JSONB NOT NULL CHECK (jsonb_typeof(votes) = 'object'),
            missing_reasons JSONB NOT NULL CHECK (jsonb_typeof(missing_reasons) = 'object'),
            PRIMARY KEY (market, session_date, definition_version, symbol, listing),
            CHECK (rating_all IS NOT DISTINCT FROM (rating_ma + rating_other) / 2)
        )
    """)
    op.execute("""
        CREATE FUNCTION research.technical_rating_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'technical_rating is append-only';
        END;
        $$
    """)
    op.execute(f"""
        CREATE TRIGGER technical_rating_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION research.technical_rating_reject_mutation()
    """)
    op.execute(
        f"ALTER TABLE {TABLE} ENABLE ALWAYS TRIGGER technical_rating_append_only"
    )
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
    op.execute(f"DROP TABLE {TABLE}")
    op.execute("DROP FUNCTION research.technical_rating_reject_mutation()")

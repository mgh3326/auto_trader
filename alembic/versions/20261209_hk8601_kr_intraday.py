"""Add append-only KR provisional evaluations."""

# expand-contract: contract-step 8601

from sqlalchemy import text

from alembic import op

revision = "20261209_hk8601_kr_intraday"
down_revision = "20261209_hk8615_kr_grades"
branch_labels = None
depends_on = None

TABLE = "research.kr_signal_provisional"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {TABLE} (
            session_date DATE NOT NULL,
            evaluated_minute TIMESTAMPTZ NOT NULL,
            symbol TEXT NOT NULL,
            venue TEXT NOT NULL CHECK (venue IN ('KRX', 'NTX')),
            basis TEXT NOT NULL CHECK (basis = 'provisional'),
            signal TEXT NOT NULL CHECK (signal = 'vol'),
            definition_version TEXT NOT NULL,
            bar_minute TIMESTAMPTZ,
            first_received_at TIMESTAMPTZ,
            status TEXT NOT NULL CHECK (status IN ('not_evaluable', 'no_signal', 'hit')),
            stage TEXT CHECK (stage IN ('surge', 'breakout')),
            reason TEXT,
            baseline_exclusions JSONB NOT NULL CHECK (jsonb_typeof(baseline_exclusions) = 'array'),
            PRIMARY KEY (session_date, evaluated_minute, symbol, venue,
                         signal, definition_version),
            FOREIGN KEY (signal, definition_version)
                REFERENCES research.kr_signal_definitions (name, version),
            CHECK ((status = 'hit') = (stage IS NOT NULL)),
            CHECK ((status = 'not_evaluable') = (reason IS NOT NULL)),
            CHECK ((bar_minute IS NULL) = (first_received_at IS NULL)),
            CHECK (bar_minute < evaluated_minute
                   AND first_received_at <= evaluated_minute + interval '1 minute'),
            CHECK (bar_minute IS NOT NULL OR status = 'not_evaluable')
        )
    """)
    op.execute(f"""
        CREATE TRIGGER kr_signal_provisional_insert_only BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW EXECUTE FUNCTION research.kr_signals_reject_mutation()
    """)
    op.execute(f"""
        CREATE TRIGGER kr_signal_provisional_no_truncate BEFORE TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION research.kr_signals_reject_mutation()
    """)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {TABLE} TO at_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_factortrail_reader')
               AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'factortrail_board_login')
            THEN
                GRANT SELECT ON {TABLE} TO at_factortrail_reader;
            END IF;
        END $$
    """)


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(text(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {TABLE})")):
        raise RuntimeError(f"refusing to downgrade: {TABLE} contains records")
    op.execute(f"DROP TABLE {TABLE}")

"""Create append-only intraday event and revision storage."""

from alembic import op

revision = "20261201_hk7807_intraday_events"
down_revision = "20261201_hk7786_scoring_holdings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS review")
    op.execute("""
        CREATE TABLE review.intraday_events (
            event_id uuid PRIMARY KEY,
            canonical_key jsonb NOT NULL UNIQUE,
            market text NOT NULL CHECK (market = 'kr'),
            scope text NOT NULL,
            symbol text NOT NULL,
            venue text NOT NULL,
            session text NOT NULL,
            kind text NOT NULL CHECK (kind IN ('price', 'disclosure', 'news')),
            event_time timestamptz,
            event_date date NOT NULL,
            precision text NOT NULL,
            first_received_at timestamptz,
            detected_at timestamptz NOT NULL,
            relation text NOT NULL CHECK (relation IN ('direct', 'sector', 'market')),
            payload jsonb NOT NULL,
            stored_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE INDEX intraday_events_scope_day
            ON review.intraday_events (scope, event_date, symbol, kind)
    """)
    op.execute("""
        CREATE TABLE review.intraday_event_revisions (
            event_id uuid NOT NULL REFERENCES review.intraday_events (event_id),
            sequence integer NOT NULL CHECK (sequence > 0),
            operation text NOT NULL,
            evidence_ref text NOT NULL,
            evidence_version text NOT NULL,
            changed_fields text[] NOT NULL CHECK (cardinality(changed_fields) > 0),
            payload jsonb NOT NULL,
            stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (event_id, sequence),
            UNIQUE (event_id, operation, evidence_ref, evidence_version)
        )
    """)
    op.execute("""
        CREATE FUNCTION review.intraday_events_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$
    """)
    for table in ("intraday_events", "intraday_event_revisions"):
        op.execute(f"""
            CREATE TRIGGER reject_mutation
            BEFORE UPDATE OR DELETE OR TRUNCATE ON review.{table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION review.intraday_events_reject_mutation()
        """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.intraday_events,
                    review.intraday_event_revisions TO at_app;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
            ) THEN
                GRANT SELECT ON review.intraday_events,
                    review.intraday_event_revisions TO at_factortrail_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM review.intraday_events)
               OR EXISTS (SELECT 1 FROM review.intraday_event_revisions) THEN
                RAISE EXCEPTION 'refusing to drop non-empty intraday event store';
            END IF;
        END
        $$
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                REVOKE SELECT, INSERT ON review.intraday_events,
                    review.intraday_event_revisions FROM at_app;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
            ) THEN
                REVOKE SELECT ON review.intraday_events,
                    review.intraday_event_revisions FROM at_factortrail_reader;
            END IF;
        END
        $$
    """)
    op.execute("DROP TABLE review.intraday_event_revisions")
    op.execute("DROP TABLE review.intraday_events")
    op.execute("DROP FUNCTION review.intraday_events_reject_mutation()")

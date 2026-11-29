"""Add an append-only Bithumb live pilot journal."""

from alembic import op

revision = "20261129_hk7392_bithumb_pilot"
down_revision = "20261129_hk5421_sleeve_kiwoom_us"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE review.bithumb_pilot_events (
            event_id uuid PRIMARY KEY,
            claim_id uuid,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            kind text NOT NULL,
            details jsonb NOT NULL,
            CHECK ((kind = 'kill') = (claim_id IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX bithumb_pilot_fences
        ON review.bithumb_pilot_events (claim_id, kind)
        WHERE kind IN ('claim', 'cancel_started', 'terminal')
    """)
    op.execute("""
        CREATE FUNCTION review.reject_bithumb_pilot_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Bithumb pilot journal is append-only';
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER bithumb_pilot_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.bithumb_pilot_events
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_bithumb_pilot_mutation()
    """)
    op.execute("""
        DO $$ BEGIN
           IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
              GRANT SELECT, INSERT ON review.bithumb_pilot_events TO at_app;
           END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM review.bithumb_pilot_events) THEN
                RAISE EXCEPTION 'Bithumb pilot journal contains evidence';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE review.bithumb_pilot_events")
    op.execute("DROP FUNCTION review.reject_bithumb_pilot_mutation()")

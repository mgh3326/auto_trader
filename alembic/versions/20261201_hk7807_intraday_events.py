"""Create append-only intraday event and revision storage."""

# expand-contract: contract-step 7807
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261201_hk7807_intraday_events"
down_revision = "20261201_hk7786_scoring_holdings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "intraday_events",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("canonical_key", postgresql.JSONB(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("venue", sa.Text(), nullable=False),
        sa.Column("session", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True)),
        sa.Column("event_date", sa.Date(), nullable=False),
        sa.Column("precision", sa.Text(), nullable=False),
        sa.Column("first_received_at", sa.DateTime(timezone=True)),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("relation", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "stored_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.CheckConstraint("market = 'kr'", name="ck_intraday_events_market"),
        sa.CheckConstraint(
            "kind IN ('price', 'disclosure', 'news')",
            name="ck_intraday_events_kind",
        ),
        sa.CheckConstraint(
            "relation IN ('direct', 'sector', 'market')",
            name="ck_intraday_events_relation",
        ),
        sa.PrimaryKeyConstraint("event_id", name="pk_intraday_events"),
        sa.UniqueConstraint("canonical_key", name="uq_intraday_events_canonical_key"),
        schema="review",
    )
    op.create_index(
        "intraday_events_scope_day",
        "intraday_events",
        ["scope", "event_date", "symbol", "kind"],
        schema="review",
    )
    op.create_table(
        "intraday_event_revisions",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("evidence_ref", sa.Text(), nullable=False),
        sa.Column("evidence_version", sa.Text(), nullable=False),
        sa.Column("changed_fields", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "stored_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.CheckConstraint("sequence > 0", name="ck_intraday_event_revisions_sequence"),
        sa.CheckConstraint(
            "cardinality(changed_fields) > 0",
            name="ck_intraday_event_revisions_changed_fields",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["review.intraday_events.event_id"],
            name="fk_intraday_event_revisions_event_id",
        ),
        sa.PrimaryKeyConstraint(
            "event_id", "sequence", name="pk_intraday_event_revisions"
        ),
        sa.UniqueConstraint(
            "event_id",
            "operation",
            "evidence_ref",
            "evidence_version",
            name="uq_intraday_event_revisions_evidence",
        ),
        schema="review",
    )
    op.create_table(
        "intraday_event_revision_receipts",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("evidence_ref", sa.Text(), nullable=False),
        sa.Column("evidence_version", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("revision_sequence", sa.Integer()),
        sa.Column(
            "stored_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.CheckConstraint(
            "revision_sequence IS NULL OR revision_sequence > 0",
            name="ck_intraday_event_revision_receipts_sequence",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["review.intraday_events.event_id"],
            name="fk_intraday_event_revision_receipts_event_id",
        ),
        sa.ForeignKeyConstraint(
            ["event_id", "revision_sequence"],
            [
                "review.intraday_event_revisions.event_id",
                "review.intraday_event_revisions.sequence",
            ],
            name="fk_intraday_event_revision_receipts_revision",
        ),
        sa.PrimaryKeyConstraint(
            "event_id",
            "operation",
            "evidence_ref",
            "evidence_version",
            name="pk_intraday_event_revision_receipts",
        ),
        schema="review",
    )
    # expand-contract: contract-step 7807
    op.execute("""
        CREATE FUNCTION review.intraday_events_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$
    """)
    # expand-contract: contract-step 7807
    op.execute("""
        CREATE TRIGGER reject_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.intraday_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.intraday_events_reject_mutation()
    """)
    # expand-contract: contract-step 7807
    op.execute("""
        CREATE TRIGGER reject_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.intraday_event_revisions
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.intraday_events_reject_mutation()
    """)
    # expand-contract: contract-step 7807
    op.execute("""
        CREATE TRIGGER reject_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.intraday_event_revision_receipts
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.intraday_events_reject_mutation()
    """)
    # expand-contract: contract-step 7807
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.intraday_events,
                    review.intraday_event_revisions,
                    review.intraday_event_revision_receipts TO at_app;
            END IF;
            IF EXISTS (
                SELECT FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
            ) THEN
                GRANT USAGE ON SCHEMA review TO at_factortrail_reader;
                GRANT SELECT ON review.intraday_events,
                    review.intraday_event_revisions,
                    review.intraday_event_revision_receipts TO at_factortrail_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    # expand-contract: contract-step 7807
    op.execute("""
        LOCK TABLE review.intraday_event_revision_receipts,
            review.intraday_event_revisions, review.intraday_events
        IN ACCESS EXCLUSIVE MODE
    """)
    # expand-contract: contract-step 7807
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.intraday_events)
               OR EXISTS (SELECT FROM review.intraday_event_revisions)
               OR EXISTS (SELECT FROM review.intraday_event_revision_receipts) THEN
                RAISE EXCEPTION 'refusing to drop non-empty intraday event store';
            END IF;
        END
        $$
    """)
    op.drop_table("intraday_event_revision_receipts", schema="review")
    op.drop_table("intraday_event_revisions", schema="review")
    op.drop_table("intraday_events", schema="review")
    # expand-contract: contract-step 7807
    op.execute("DROP FUNCTION review.intraday_events_reject_mutation()")

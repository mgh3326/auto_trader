"""Add an append-only Bithumb live pilot journal."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261129_hk7392_bithumb_pilot"
down_revision = ("20261129_hk7326_dbsec_md", "20261129_hk7360_us_pfwd")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bithumb_pilot_events",
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("claim_id", sa.Uuid()),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'kill') = (claim_id IS NULL)", name="ck_bithumb_pilot_claim"
        ),
        schema="review",
    )
    op.create_index(
        "bithumb_pilot_fences",
        "bithumb_pilot_events",
        ["claim_id", "kind"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind IN ('claim', 'cancel_started', 'terminal')"),
    )
    # expand-contract: contract-step 7392
    op.execute("""
        CREATE FUNCTION review.reject_bithumb_pilot_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Bithumb pilot journal is append-only';
        END;
        $$
    """)
    # expand-contract: contract-step 7392
    op.execute("""
        CREATE TRIGGER bithumb_pilot_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.bithumb_pilot_events
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_bithumb_pilot_mutation()
    """)
    # expand-contract: contract-step 7392
    op.execute("""
        DO $$ BEGIN
           IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
              GRANT SELECT, INSERT ON review.bithumb_pilot_events TO at_app;
           END IF;
        END; $$
    """)


def downgrade() -> None:
    # expand-contract: contract-step 7392
    op.execute("LOCK TABLE review.bithumb_pilot_events IN ACCESS EXCLUSIVE MODE")
    # expand-contract: contract-step 7392
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM review.bithumb_pilot_events) THEN
                RAISE EXCEPTION 'Bithumb pilot journal contains evidence';
            END IF;
        END; $$
    """)
    # expand-contract: contract-step 7392
    op.execute("DROP TABLE review.bithumb_pilot_events")
    # expand-contract: contract-step 7392
    op.execute("DROP FUNCTION review.reject_bithumb_pilot_mutation()")

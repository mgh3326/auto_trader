"""Store immutable candidate scoring runs."""

# expand-contract: expand-step 7457

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261130_hk7457_scoring"
down_revision = "20261130_hk7456_us_day_shadow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candidate_scoring_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("venue", sa.Text(), nullable=False),
        sa.Column("session", sa.Text(), nullable=False),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "stored_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("payload", JSONB(), nullable=False),
        sa.CheckConstraint(
            "market IN ('kr', 'us', 'upbit', 'binance')",
            name="ck_candidate_scoring_market",
        ),
        sa.CheckConstraint(
            "(market, venue) IN (('kr', 'KRX'), ('kr', 'NXT'), ('us', 'US'), "
            "('upbit', 'UPBIT'), ('binance', 'BINANCE'))",
            name="ck_candidate_scoring_venue",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'", name="ck_candidate_scoring_payload"
        ),
        schema="review",
    )
    op.create_index(
        "ix_candidate_scoring_market_cutoff",
        "candidate_scoring_runs",
        ["market", "cutoff_at", "stored_at", "id"],
        schema="review",
    )
    # expand-contract: contract-step 7457
    op.execute("""
        CREATE FUNCTION review.reject_candidate_scoring_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'candidate scoring runs are append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 7457
    op.execute("""
        CREATE TRIGGER trg_candidate_scoring_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_scoring_runs
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_scoring_mutation();
    """)
    # expand-contract: contract-step 7457
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.candidate_scoring_runs TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE review.candidate_scoring_runs IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.candidate_scoring_runs) THEN
                RAISE EXCEPTION 'cannot downgrade with stored candidate scoring runs';
            END IF;
        END
        $$;
    """)
    op.drop_table("candidate_scoring_runs", schema="review")
    op.execute("DROP FUNCTION review.reject_candidate_scoring_mutation()")

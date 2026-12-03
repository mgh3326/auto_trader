"""Add the append-only candidate detection and outcome journal."""

# expand-contract: expand-step 7545

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261130_hk7545_early"
down_revision = "20261130_hk7543_auction_obs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candidate_early_detections",
        sa.Column("market", sa.Text(), primary_key=True),
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("symbol", sa.Text(), primary_key=True),
        sa.Column("rule", sa.Text(), primary_key=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.CheckConstraint(
            "market IN ('kr', 'us', 'upbit', 'binance')",
            name="ck_early_detection_market",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'", name="ck_early_detection_payload"
        ),
        schema="review",
    )
    op.create_table(
        "candidate_early_labels",
        sa.Column("market", sa.Text(), primary_key=True),
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("symbol", sa.Text(), primary_key=True),
        sa.Column("rule", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("label_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["market", "session_date", "symbol", "rule"],
            [
                "review.candidate_early_detections.market",
                "review.candidate_early_detections.session_date",
                "review.candidate_early_detections.symbol",
                "review.candidate_early_detections.rule",
            ],
        ),
        sa.CheckConstraint(
            "kind IN ('30', '60', 'session')", name="ck_early_label_kind"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'", name="ck_early_label_payload"
        ),
        schema="review",
    )
    # expand-contract: contract-step 7545
    op.execute("""
        CREATE FUNCTION review.reject_candidate_early_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'candidate early detection journal is append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 7545
    op.execute("""
        CREATE TRIGGER trg_candidate_early_detections_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_early_detections
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_early_mutation();
    """)
    # expand-contract: contract-step 7545
    op.execute("""
        CREATE TRIGGER trg_candidate_early_labels_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_early_labels
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_early_mutation();
    """)
    # expand-contract: contract-step 7545
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.candidate_early_detections,
                    review.candidate_early_labels TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.candidate_early_detections, review.candidate_early_labels"
        " IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.candidate_early_detections) THEN
                RAISE EXCEPTION 'cannot downgrade with stored candidate detections';
            END IF;
        END
        $$;
    """)
    op.drop_table("candidate_early_labels", schema="review")
    op.drop_table("candidate_early_detections", schema="review")
    op.execute("DROP FUNCTION review.reject_candidate_early_mutation()")

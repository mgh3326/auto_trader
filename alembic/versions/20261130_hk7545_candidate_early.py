"""Add the append-only candidate detection and outcome journal."""

# expand-contract: expand-step 7545

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261130_hk7545_early"
down_revision = "20261130_hk7543_auction_obs"
branch_labels = None
depends_on = None

_DETECTIONS = "candidate_early_detections"
_LABELS = "candidate_early_labels"
_KEYS = ("market", "session_date", "symbol", "rule")


def _identity() -> tuple[sa.Column, ...]:
    return (
        sa.Column("market", sa.Text(), primary_key=True),
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("symbol", sa.Text(), primary_key=True),
        sa.Column("rule", sa.Text(), primary_key=True),
    )


def upgrade() -> None:
    op.create_table(
        _DETECTIONS,
        *_identity(),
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
        _LABELS,
        *_identity(),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("label_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            _KEYS, [f"review.{_DETECTIONS}.{key}" for key in _KEYS]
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
    for table in (_DETECTIONS, _LABELS):
        # expand-contract: contract-step 7545
        op.execute(f"""
            CREATE TRIGGER trg_{table}_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE ON review.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_early_mutation();
        """)
        # expand-contract: contract-step 7545
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                    GRANT SELECT, INSERT ON review.{table} TO at_app;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    op.execute(
        f"LOCK TABLE review.{_DETECTIONS}, review.{_LABELS} IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.{_DETECTIONS}) THEN
                RAISE EXCEPTION 'cannot downgrade with stored candidate detections';
            END IF;
        END
        $$;
    """)
    op.drop_table(_LABELS, schema="review")
    op.drop_table(_DETECTIONS, schema="review")
    op.execute("DROP FUNCTION review.reject_candidate_early_mutation()")

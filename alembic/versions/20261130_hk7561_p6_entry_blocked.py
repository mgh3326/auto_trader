"""Add the insert-only P6 refused-entry record (hk 7561).

A row records why ``run-once --symbol S`` did not send S's entry. It is not an
order. It lives outside ``review.kis_us_daymarket_pilot_events`` so a runner
from before hk 7561 never reads it after an application rollback.
"""

# expand-contract: expand-step 7561

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261130_hk7561_p6_entry_block"
down_revision: str | Sequence[str] | None = "20261130_hk7545_early"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "kis_us_daymarket_pilot_entry_blocks",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("signal_id", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "signal_id <> '' AND symbol <> '' AND reason <> ''",
            name="ck_kis_us_daymarket_entry_block_fields",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_kis_us_daymarket_entry_block_payload",
        ),
        schema="review",
    )
    # The mutation-reject function belongs to hk 7422's journal migration.
    # expand-contract: contract-step 7561
    op.execute(
        "CREATE TRIGGER trg_kis_us_daymarket_entry_blocks_insert_only "
        "BEFORE UPDATE OR DELETE ON review.kis_us_daymarket_pilot_entry_blocks "
        "FOR EACH ROW EXECUTE FUNCTION review.kis_us_daymarket_reject_mutation()"
    )
    # expand-contract: contract-step 7561
    op.execute(
        "CREATE TRIGGER trg_kis_us_daymarket_entry_blocks_no_truncate "
        "BEFORE TRUNCATE ON review.kis_us_daymarket_pilot_entry_blocks "
        "FOR EACH STATEMENT EXECUTE FUNCTION review.kis_us_daymarket_reject_mutation()"
    )
    # expand-contract: contract-step 7561
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.kis_us_daymarket_pilot_entry_blocks TO at_app;
            END IF;
        END; $$"""
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.kis_us_daymarket_pilot_entry_blocks IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM review.kis_us_daymarket_pilot_entry_blocks) THEN
            RAISE EXCEPTION 'P6 refused-entry records exist. Preserve them during application rollback.';
        END IF;
        END; $$"""
    )
    op.drop_table("kis_us_daymarket_pilot_entry_blocks", schema="review")

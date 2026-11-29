"""Add the append-only KIS US day-market P6 pilot journal (hk 7422)."""

# expand-contract: expand-step 7422

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261130_hk7422_kis_us_daymarket"
down_revision: str | Sequence[str] | None = "20261129_hk7373_kis_live_p2_nxt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "kis_us_daymarket_pilot_events",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("signal_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('claim', 'ack', 'unresolved', 'filled', 'cancel_claim', "
            "'cancel_ack', 'cancelled', 'rejected', 'position_report', 'kill')",
            name="ck_kis_us_daymarket_event_kind",
        ),
        sa.CheckConstraint(
            "(kind = 'kill' AND signal_id = '') OR (kind <> 'kill' AND signal_id <> '')",
            name="ck_kis_us_daymarket_event_signal",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_kis_us_daymarket_event_payload",
        ),
        schema="review",
    )
    op.create_index(
        "uq_kis_us_daymarket_once",
        "kis_us_daymarket_pilot_events",
        ["signal_id", "kind"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind IN ('claim', 'cancel_claim', 'kill')"),
    )
    # expand-contract: contract-step 7422
    op.execute(
        """CREATE FUNCTION review.kis_us_daymarket_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    # expand-contract: contract-step 7422
    op.execute(
        "CREATE TRIGGER trg_kis_us_daymarket_insert_only "
        "BEFORE UPDATE OR DELETE ON review.kis_us_daymarket_pilot_events "
        "FOR EACH ROW EXECUTE FUNCTION review.kis_us_daymarket_reject_mutation()"
    )
    # expand-contract: contract-step 7422
    op.execute(
        "CREATE TRIGGER trg_kis_us_daymarket_no_truncate "
        "BEFORE TRUNCATE ON review.kis_us_daymarket_pilot_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION review.kis_us_daymarket_reject_mutation()"
    )
    # expand-contract: contract-step 7422
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.kis_us_daymarket_pilot_events TO at_app;
            END IF;
        END; $$"""
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.kis_us_daymarket_pilot_events IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM review.kis_us_daymarket_pilot_events) THEN
            RAISE EXCEPTION 'KIS US day-market pilot journal has events. Preserve it during application rollback.';
        END IF;
        END; $$"""
    )
    op.drop_table("kis_us_daymarket_pilot_events", schema="review")
    op.execute("DROP FUNCTION review.kis_us_daymarket_reject_mutation()")

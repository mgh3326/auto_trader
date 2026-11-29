"""Add the fleet-wide append-only KIS NXT P2 pilot journal (hk 7373)."""

# expand-contract: expand-step 7373

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7373_kis_live_p2_nxt"
down_revision: str | Sequence[str] | None = (
    "20261129_hk7326_dbsec_md",
    "20261129_hk7360_us_pfwd",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "kis_live_p2_nxt_events",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("signal_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('claim', 'ack', 'unresolved', 'filled', 'cancel_claim', "
            "'cancel_ack', 'cancelled', 'rejected', 'cost_update', 'buy_ceiling', 'kill')",
            name="ck_kis_live_p2_nxt_event_kind",
        ),
        sa.CheckConstraint(
            "(kind = 'kill' AND signal_id = '') OR (kind <> 'kill' AND signal_id <> '')",
            name="ck_kis_live_p2_nxt_event_signal",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_kis_live_p2_nxt_event_payload",
        ),
        schema="review",
    )
    op.create_index(
        "uq_kis_live_p2_nxt_once",
        "kis_live_p2_nxt_events",
        ["signal_id", "kind"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind IN ('claim', 'cancel_claim', 'kill')"),
    )
    # expand-contract: contract-step 7373
    op.execute(
        """CREATE FUNCTION review.kis_live_p2_nxt_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    # expand-contract: contract-step 7373
    op.execute(
        "CREATE TRIGGER trg_kis_live_p2_nxt_insert_only "
        "BEFORE UPDATE OR DELETE ON review.kis_live_p2_nxt_events "
        "FOR EACH ROW EXECUTE FUNCTION review.kis_live_p2_nxt_reject_mutation()"
    )
    # expand-contract: contract-step 7373
    op.execute(
        "CREATE TRIGGER trg_kis_live_p2_nxt_no_truncate "
        "BEFORE TRUNCATE ON review.kis_live_p2_nxt_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION review.kis_live_p2_nxt_reject_mutation()"
    )
    # expand-contract: contract-step 7373
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.kis_live_p2_nxt_events TO at_app;
            END IF;
        END; $$"""
    )


def downgrade() -> None:
    op.execute("LOCK TABLE review.kis_live_p2_nxt_events IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM review.kis_live_p2_nxt_events) THEN
            RAISE EXCEPTION 'KIS NXT pilot journal has events. Preserve it during application rollback.';
        END IF;
        END; $$"""
    )
    op.drop_table("kis_live_p2_nxt_events", schema="review")
    op.execute("DROP FUNCTION review.kis_live_p2_nxt_reject_mutation()")

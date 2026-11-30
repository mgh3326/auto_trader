"""Add the shared pilot global-loss kill ledger (hk 7441)."""

# expand-contract: expand-step 7441

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261201_hk7441_pilot_safety"
down_revision: str | Sequence[str] | None = "20261130_hk7561_p6_entry_block"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pilot_global_kill_events",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("pilot", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "kind IN ('global_kill', 'operator_resume')",
            name="ck_pilot_global_kill_event_kind",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(details) = 'object'",
            name="ck_pilot_global_kill_event_details",
        ),
        sa.CheckConstraint(
            "kind <> 'operator_resume' OR ("
            "coalesce(details->>'actor', '') ~ "
            "'^operator:[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}$' "
            "AND lower(details->>'actor') <> 'operator:auto_trader-design')",
            name="ck_pilot_global_resume_actor",
        ),
        schema="review",
    )
    # expand-contract: contract-step 7441
    op.execute(
        """CREATE FUNCTION review.pilot_global_kill_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_global_kill_insert_only "
        "BEFORE UPDATE OR DELETE ON review.pilot_global_kill_events "
        "FOR EACH ROW EXECUTE FUNCTION review.pilot_global_kill_reject_mutation()"
    )
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_global_kill_no_truncate "
        "BEFORE TRUNCATE ON review.pilot_global_kill_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION review.pilot_global_kill_reject_mutation()"
    )
    # expand-contract: contract-step 7441
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.pilot_global_kill_events TO at_app;
            END IF;
        END; $$"""
    )

    # expand-contract: contract-step 7441
    op.execute("""
        CREATE FUNCTION review.pilot_lock_evidence_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(7441001);
            RETURN NEW;
        END;
        $$
    """)
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_lock_evidence_write BEFORE INSERT ON review.kis_live_p2_nxt_events "
        "FOR EACH ROW EXECUTE FUNCTION review.pilot_lock_evidence_write()"
    )
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_lock_evidence_write BEFORE INSERT ON review.binance_usdm_pilot_events "
        "FOR EACH ROW EXECUTE FUNCTION review.pilot_lock_evidence_write()"
    )
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_lock_evidence_write BEFORE INSERT ON review.bithumb_pilot_events "
        "FOR EACH ROW EXECUTE FUNCTION review.pilot_lock_evidence_write()"
    )
    # expand-contract: contract-step 7441
    op.execute(
        "CREATE TRIGGER trg_pilot_lock_evidence_write BEFORE INSERT ON review.kis_us_daymarket_pilot_events "
        "FOR EACH ROW EXECUTE FUNCTION review.pilot_lock_evidence_write()"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE review.pilot_global_kill_events IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM review.pilot_global_kill_events) THEN
            RAISE EXCEPTION 'Pilot global kill ledger has events. Preserve it during application rollback.';
        END IF;
        END; $$"""
    )
    op.execute(
        "DROP TRIGGER trg_pilot_lock_evidence_write ON review.kis_live_p2_nxt_events"
    )
    op.execute(
        "DROP TRIGGER trg_pilot_lock_evidence_write ON review.binance_usdm_pilot_events"
    )
    op.execute(
        "DROP TRIGGER trg_pilot_lock_evidence_write ON review.bithumb_pilot_events"
    )
    op.execute(
        "DROP TRIGGER trg_pilot_lock_evidence_write ON review.kis_us_daymarket_pilot_events"
    )
    op.execute("DROP FUNCTION review.pilot_lock_evidence_write()")
    op.drop_table("pilot_global_kill_events", schema="review")
    op.execute("DROP FUNCTION review.pilot_global_kill_reject_mutation()")

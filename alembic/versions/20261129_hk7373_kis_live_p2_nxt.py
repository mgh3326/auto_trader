"""Add the fleet-wide append-only KIS NXT P2 pilot journal (hk 7373)."""

# expand-contract: expand-step 7373

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7373_kis_live_p2_nxt"
down_revision: str | Sequence[str] | None = "20261129_hk7314_mock_signal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kis_live_p2_nxt_events"
_QUALIFIED = f"review.{_TABLE}"
_GUARD = "review.kis_live_p2_nxt_reject_mutation"


def upgrade() -> None:
    op.create_table(
        _TABLE,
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
        _TABLE,
        ["signal_id", "kind"],
        unique=True,
        schema="review",
        postgresql_where=sa.text("kind IN ('claim', 'cancel_claim', 'kill')"),
    )
    op.execute(
        f"""CREATE FUNCTION {_GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$"""
    )
    op.execute(
        f"CREATE TRIGGER trg_kis_live_p2_nxt_insert_only "
        f"BEFORE UPDATE OR DELETE ON {_QUALIFIED} "
        f"FOR EACH ROW EXECUTE FUNCTION {_GUARD}()"
    )
    op.execute(
        f"CREATE TRIGGER trg_kis_live_p2_nxt_no_truncate "
        f"BEFORE TRUNCATE ON {_QUALIFIED} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {_GUARD}()"
    )
    op.execute(
        f"""DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {_QUALIFIED} TO at_app;
            END IF;
        END $$"""
    )


def downgrade() -> None:
    op.execute(f"LOCK TABLE {_QUALIFIED} IN ACCESS EXCLUSIVE MODE")
    op.execute(
        f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM {_QUALIFIED}) THEN
            RAISE EXCEPTION 'KIS NXT pilot journal has events. Preserve it during application rollback.';
        END IF;
        END $$"""
    )
    op.drop_table(_TABLE, schema="review")
    op.execute(f"DROP FUNCTION {_GUARD}()")

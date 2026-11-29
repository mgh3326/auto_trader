"""Append-only Binance USD-M pilot journal (hk 7393)."""

# expand-contract: contract-step 7393

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261129_hk7393_usdm_pilot"
down_revision = ("20261129_hk7315_merge_heads", "20261129_hk7369_usdm_income")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "binance_usdm_pilot_events",
        sa.Column("fingerprint", sa.Text(), primary_key=True),
        sa.Column("event_key", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("details", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('claim','outcome','kill','exit_due','assessment','dispatch')",
            name="kind",
        ),
        schema="review",
    )
    op.execute("""
        CREATE FUNCTION review.binance_usdm_pilot_immutable() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'USD-M pilot journal is append only'; END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER binance_usdm_pilot_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.binance_usdm_pilot_events
        FOR EACH STATEMENT EXECUTE FUNCTION review.binance_usdm_pilot_immutable()
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
            GRANT SELECT, INSERT ON review.binance_usdm_pilot_events TO at_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          LOCK TABLE review.binance_usdm_pilot_events IN ACCESS EXCLUSIVE MODE;
          IF EXISTS (SELECT 1 FROM review.binance_usdm_pilot_events) THEN
            RAISE EXCEPTION 'USD-M pilot journal contains evidence';
          END IF;
        END $$
    """)
    op.drop_table("binance_usdm_pilot_events", schema="review")
    op.execute("DROP FUNCTION review.binance_usdm_pilot_immutable()")

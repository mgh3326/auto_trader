"""hk 7901: append-only KR 5-minute RSI observations (research.kr_rsi_5m).

Revision ID: 20261202_hk7901_kr_rsi_5m
Revises: 20261201_hk7857_toss_ai
Create Date: 2026-12-02

Additive: one new table in ``research``, nothing else is touched. It is the
hk 7790 recorder's store (``scripts.record_rsi_5m`` →
``app.services.research_candles.rsi_5m``): one row per (symbol, stored venue,
5-minute bucket start, policy version) carrying the Wilder RSI(14) or a
closed-vocabulary reason, the running first-receipt time, the ``late`` flag
and the DB receipt ``stored_at``. Scoring policy v5's provisional ``rsi_5m``
factor reads it (``app.services.candidate_scoring.provisional``).

Insert-only, exactly as the hk 7790 draft states
(``docs/design/migration-drafts/hk7790-rsi-5m.sql``, retired by this revision):
``research.kr_rsi_5m_reject_mutation()`` raises ``restrict_violation`` on
UPDATE, DELETE and TRUNCATE.

Conditional grants (hard rule 18), each only when its role exists:
``at_app`` gets schema ``research`` USAGE plus SELECT, INSERT — the recorder
inserts and the scoring reader selects; ``at_factortrail_reader`` gets schema
``research`` USAGE plus SELECT, as the draft states.

Downgrade refuses while the table has rows (first-receipt provenance would be
lost), then drops the table and the trigger function.
"""

# expand-contract: contract-step 7901
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261202_hk7901_kr_rsi_5m"
down_revision: str | Sequence[str] | None = "20261201_hk7857_toss_ai"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "research.kr_rsi_5m"
TRIGGER_FUNCTION = "research.kr_rsi_5m_reject_mutation"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS research")
    op.create_table(
        "kr_rsi_5m",
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("venue", sa.Text(), nullable=False),
        sa.Column("bucket_start", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("rsi", postgresql.DOUBLE_PRECISION(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("late", sa.Boolean(), nullable=False),
        sa.Column(
            "stored_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.PrimaryKeyConstraint(
            "symbol",
            "venue",
            "bucket_start",
            "policy_version",
            name="pk_research_kr_rsi_5m",
        ),
        sa.CheckConstraint(
            "venue IN ('KRX', 'NTX')",
            name="ck_research_kr_rsi_5m_venue",
        ),
        sa.CheckConstraint(
            "rsi BETWEEN 0 AND 100",
            name="ck_research_kr_rsi_5m_rsi",
        ),
        sa.CheckConstraint(
            "reason IN ('insufficient_bars', 'undefined_rsi')",
            name="ck_research_kr_rsi_5m_reason",
        ),
        sa.CheckConstraint(
            "(rsi IS NULL) = (reason IS NOT NULL)",
            name="ck_research_kr_rsi_5m_rsi_reason",
        ),
        schema="research",
    )
    op.execute(
        f"""
        CREATE FUNCTION {TRIGGER_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'research.kr_rsi_5m is append-only'
                USING ERRCODE = 'restrict_violation';
        END
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE OR TRUNCATE
        ON {TABLE} FOR EACH STATEMENT
        EXECUTE FUNCTION {TRIGGER_FUNCTION}()
        """
    )
    # Hard rule 18: conditional grants, the roles may be absent in dev/CI.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
                GRANT USAGE ON SCHEMA research TO at_app;
                GRANT SELECT, INSERT ON {TABLE} TO at_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                       WHERE rolname = 'at_factortrail_reader') THEN
                GRANT USAGE ON SCHEMA research TO at_factortrail_reader;
                GRANT SELECT ON {TABLE} TO at_factortrail_reader;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    # Held through the emptiness check and the DROP (same transaction): a
    # recorder INSERT cannot commit between them and be dropped with its
    # first-receipt time.
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {TABLE} LIMIT 1) THEN
                RAISE EXCEPTION
                    'cannot downgrade nonempty research.kr_rsi_5m: rows exist (first-receipt provenance would be lost)'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
        """
    )
    op.drop_table("kr_rsi_5m", schema="research")
    op.execute(f"DROP FUNCTION {TRIGGER_FUNCTION}()")

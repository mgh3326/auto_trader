"""Add the append-only US premarket forward record (hk 7360).

Two insert-only research tables: one signal row per (strategy version, decision
time, symbol, arm) and one label row per (signal, horizon). Additive only; no
existing table changes. Both tables refuse UPDATE, DELETE and TRUNCATE for every
role, and the application role gets SELECT and INSERT only, conditionally (the
Stage-4 role may not exist in development or CI databases).
"""

# expand-contract: contract-step 7360

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261129_hk7360_us_pfwd"
down_revision: str | Sequence[str] | None = "20261129_hk5421_sleeve_kiwoom_us"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNALS = "research.us_premarket_forward_signals"
LABELS = "research.us_premarket_forward_labels"
TRIGGER_FUNCTION = "public.us_premarket_forward_reject_mutation"

GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION {TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_us_pf_signals_insert_only ON {SIGNALS}",
    f"CREATE TRIGGER trg_us_pf_signals_insert_only BEFORE UPDATE OR DELETE ON {SIGNALS} "
    f"FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_us_pf_signals_no_truncate ON {SIGNALS}",
    f"CREATE TRIGGER trg_us_pf_signals_no_truncate BEFORE TRUNCATE ON {SIGNALS} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_us_pf_labels_insert_only ON {LABELS}",
    f"CREATE TRIGGER trg_us_pf_labels_insert_only BEFORE UPDATE OR DELETE ON {LABELS} "
    f"FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_us_pf_labels_no_truncate ON {LABELS}",
    f"CREATE TRIGGER trg_us_pf_labels_no_truncate BEFORE TRUNCATE ON {LABELS} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
)

GRANT_DDL: tuple[str, ...] = (
    """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT USAGE ON SCHEMA research TO at_app; END IF; END $$""",
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON {SIGNALS} TO at_app; END IF; END $$""",
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON {LABELS} TO at_app; END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        "us_premarket_forward_signals",
        sa.Column("signal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("strategy_version", sa.Text(), nullable=False),
        sa.Column("rule_sha256", sa.Text(), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("decision_slot", sa.Text(), nullable=False),
        sa.Column("decision_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("session_segment", sa.Text(), nullable=False),
        sa.Column("arm", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("score_pct", sa.Numeric(), nullable=True),
        sa.Column("score_source", sa.Text(), nullable=True),
        sa.Column("score_observed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("threshold_pct", sa.Numeric(), nullable=False),
        sa.Column("entered", sa.Boolean(), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=False),
        sa.Column("usable_event_count", sa.Integer(), nullable=False),
        sa.Column(
            "event_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "event_exclusions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "candidate_sources",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
        ),
        sa.Column("entry_venue", sa.Text(), nullable=True),
        sa.Column("entry_bar_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("entry_price", sa.Numeric(), nullable=True),
        sa.Column("entry_reason", sa.Text(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("signal_id", name="pk_us_premarket_forward_signals"),
        sa.UniqueConstraint(
            "strategy_version",
            "decision_at",
            "symbol",
            "arm",
            name="uq_us_premarket_forward_signals_key",
        ),
        sa.CheckConstraint(
            "decision_slot IN ('pre', 'regular', 'post')",
            name="ck_us_premarket_forward_signals_slot",
        ),
        sa.CheckConstraint(
            "(decision_slot = 'pre' AND session_segment = 'US_PRE') "
            "OR (decision_slot = 'regular' AND session_segment = 'US_REGULAR') "
            "OR (decision_slot = 'post' AND session_segment = 'US_POST')",
            name="ck_us_premarket_forward_signals_segment",
        ),
        sa.CheckConstraint(
            "arm IN ('A', 'B', 'C')",
            name="ck_us_premarket_forward_signals_arm",
        ),
        sa.CheckConstraint(
            "score_source IS NULL OR score_source IN ('momentum', 'screener_prior_day')",
            name="ck_us_premarket_forward_signals_score_source",
        ),
        sa.CheckConstraint(
            "entered = false OR (score_pct IS NOT NULL AND score_pct >= threshold_pct)",
            name="ck_us_premarket_forward_signals_entered_scored",
        ),
        sa.CheckConstraint(
            "usable_event_count >= 0",
            name="ck_us_premarket_forward_signals_event_count",
        ),
        sa.CheckConstraint(
            "entry_reason IN ('measured', 'no_recent_bar')",
            name="ck_us_premarket_forward_signals_entry_reason",
        ),
        sa.CheckConstraint(
            "(entry_price IS NULL) = (entry_bar_at IS NULL) "
            "AND (entry_price IS NULL) = (entry_venue IS NULL)",
            name="ck_us_premarket_forward_signals_entry_complete",
        ),
        sa.CheckConstraint(
            "(entry_reason = 'measured') = (entry_price IS NOT NULL)",
            name="ck_us_premarket_forward_signals_entry_consistent",
        ),
        sa.CheckConstraint(
            "entry_price IS NULL OR entry_price > 0",
            name="ck_us_premarket_forward_signals_entry_positive",
        ),
        schema="research",
    )
    op.create_table(
        "us_premarket_forward_labels",
        sa.Column("signal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("horizon", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("exit_bar_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("exit_price", sa.Numeric(), nullable=True),
        sa.Column("return_rate", sa.Numeric(), nullable=True),
        sa.Column(
            "labeled_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint(
            "signal_id", "horizon", name="pk_us_premarket_forward_labels"
        ),
        sa.ForeignKeyConstraint(
            ["signal_id"],
            ["research.us_premarket_forward_signals.signal_id"],
            name="fk_us_premarket_forward_labels_signal",
        ),
        sa.CheckConstraint(
            "horizon IN ('5m', '30m', '120m', 'session_close')",
            name="ck_us_premarket_forward_labels_horizon",
        ),
        sa.CheckConstraint(
            "status IN ('measured', 'unmeasured')",
            name="ck_us_premarket_forward_labels_status",
        ),
        sa.CheckConstraint(
            "(status = 'measured' AND exit_bar_at IS NOT NULL "
            "AND exit_price IS NOT NULL AND return_rate IS NOT NULL "
            "AND exit_price > 0) "
            "OR (status = 'unmeasured' AND exit_bar_at IS NULL "
            "AND exit_price IS NULL AND return_rate IS NULL)",
            name="ck_us_premarket_forward_labels_measured_complete",
        ),
        schema="research",
    )
    for statement in GUARD_DDL:
        op.execute(statement)
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    connection = op.get_bind()
    for table in (LABELS, SIGNALS):
        connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM {table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    op.execute(f"DROP TRIGGER IF EXISTS trg_us_pf_labels_no_truncate ON {LABELS}")
    op.execute(f"DROP TRIGGER IF EXISTS trg_us_pf_labels_insert_only ON {LABELS}")
    op.execute(f"DROP TRIGGER IF EXISTS trg_us_pf_signals_no_truncate ON {SIGNALS}")
    op.execute(f"DROP TRIGGER IF EXISTS trg_us_pf_signals_insert_only ON {SIGNALS}")
    op.drop_table("us_premarket_forward_labels", schema="research")
    op.drop_table("us_premarket_forward_signals", schema="research")
    op.execute(f"DROP FUNCTION IF EXISTS {TRIGGER_FUNCTION}()")

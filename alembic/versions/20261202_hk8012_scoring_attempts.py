"""hk 8012: record every candidate scoring build attempt.

Revision ID: 20261202_hk8012_attempts
Revises: 20261202_hk8005_plan_excluded

A failed build rolls back and used to leave nothing, so the board kept showing
the previous run with no sign that newer builds were failing (2026-12-02 07:52
KST, hk 8010). ``review.candidate_scoring_attempts`` gets one row per attempt:
``stored`` (with the run id) or ``failed`` (with a closed reason class and the
exception class name).

Additive only: one new table, one trigger function, a conditional ``at_app``
grant (SELECT, INSERT). UPDATE, DELETE and TRUNCATE are rejected for every role.
Downgrade refuses while any attempt row exists.
"""

# expand-contract: expand-step 8012

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261202_hk8012_attempts"
down_revision: str | Sequence[str] | None = "20261202_hk8005_plan_excluded"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The closed vocabularies; ``app.services.candidate_scoring.attempts`` repeats
# them and a test pins the two copies together.
_TRIGGER_KINDS = "('schedule', 'change')"
_FAILURE_REASONS = "('database_error', 'timeout', 'build_error')"


def upgrade() -> None:
    op.create_table(
        "candidate_scoring_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("trigger_kind", sa.Text(), nullable=False),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("exception_class", sa.Text(), nullable=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("review.candidate_scoring_runs.id"),
            nullable=True,
        ),
        sa.CheckConstraint(
            "market IN ('kr', 'us', 'upbit', 'binance')",
            name="ck_candidate_scoring_attempts_market",
        ),
        sa.CheckConstraint(
            f"trigger_kind IN {_TRIGGER_KINDS}",
            name="ck_candidate_scoring_attempts_trigger",
        ),
        sa.CheckConstraint(
            "finished_at >= started_at", name="ck_candidate_scoring_attempts_times"
        ),
        # A stored attempt names its run; a failed one names its reason and
        # class and has no run. Nothing else is representable.
        sa.CheckConstraint(
            "(outcome = 'stored' AND run_id IS NOT NULL AND failure_reason IS NULL"
            " AND exception_class IS NULL)"
            " OR (outcome = 'failed' AND run_id IS NULL"
            f" AND failure_reason IN {_FAILURE_REASONS}"
            " AND exception_class IS NOT NULL AND char_length(exception_class) <= 100)",
            name="ck_candidate_scoring_attempts_outcome",
        ),
        schema="review",
    )
    op.create_index(
        "ix_candidate_scoring_attempts_market_finished",
        "candidate_scoring_attempts",
        ["market", sa.text("finished_at DESC"), sa.text("id DESC")],
        schema="review",
    )
    op.create_index(
        "ix_candidate_scoring_attempts_failed",
        "candidate_scoring_attempts",
        ["market", sa.text("finished_at DESC"), sa.text("id DESC")],
        schema="review",
        postgresql_where=sa.text("outcome = 'failed'"),
    )
    # expand-contract: contract-step 8012
    op.execute("""
        CREATE FUNCTION review.reject_candidate_scoring_attempt_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'candidate scoring attempts are append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8012
    op.execute("""
        CREATE TRIGGER trg_candidate_scoring_attempts_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_scoring_attempts
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_candidate_scoring_attempt_mutation();
    """)
    # Project rule 18: grant the app role object by object, only if it exists.
    # expand-contract: contract-step 8012
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.candidate_scoring_attempts TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE review.candidate_scoring_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.candidate_scoring_attempts) THEN
                RAISE EXCEPTION
                    'cannot downgrade with stored candidate scoring attempts';
            END IF;
        END
        $$;
    """)
    op.drop_table("candidate_scoring_attempts", schema="review")
    op.execute("DROP FUNCTION review.reject_candidate_scoring_attempt_mutation()")

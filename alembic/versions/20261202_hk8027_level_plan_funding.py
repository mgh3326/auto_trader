"""hk 8027: record every level plan buy funding decision.

Revision ID: 20261202_hk8027_plan_funding
Revises: 20261202_hk8004_level_intent, 20261202_hk8034_flow_confirm

A level plan buy intent reserves its notional against the mock account's orderable
cash, and plans that trigger together are funded in scoring-rank order until the
cash runs out. The reservation itself is derived from the intent journal and the
ledger evidence; this table only records *why* each plan was or was not funded:
``funded``, ``not_funded`` (the cash did not cover it, or a higher rank did not
fit and ended the round) or ``cash_unknown`` (the cash could not be read; nothing
was issued).

Additive only: one new table, one trigger function, a conditional ``at_app`` grant
(SELECT, INSERT). UPDATE, DELETE and TRUNCATE are rejected for every role.
Downgrade refuses while any decision row exists.

The two parents are the heads ``main`` carried when this was written (hk 8004 and
hk 8034 both extend hk 8024); revising both leaves one head.
"""

# expand-contract: expand-step 8027

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261202_hk8027_plan_funding"
down_revision: str | Sequence[str] | None = (
    "20261202_hk8004_level_intent",
    "20261202_hk8034_flow_confirm",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The closed vocabularies below are repeated by
    # ``app.services.execution_intent_gateway.level_plan_funding``; a test pins them.
    op.create_table(
        "level_plan_funding_decisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("account_ref", sa.Text(), nullable=False),
        sa.Column("plan_id", sa.BigInteger(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("scoring_run_id", sa.Uuid(), nullable=True),
        sa.Column("scoring_rank", sa.Integer(), nullable=True),
        sa.Column("scoring_score", sa.Text(), nullable=True),
        sa.Column("requested_krw", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("cash_krw", sa.BigInteger(), nullable=True),
        sa.Column("cash_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reserved_krw", sa.BigInteger(), nullable=True),
        sa.Column("available_krw", sa.BigInteger(), nullable=True),
        sa.Column("intent_id", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "requested_krw > 0", name="ck_level_plan_funding_requested_positive"
        ),
        # One outcome, one closed reason, and exactly the numbers that outcome can
        # know: funded and not_funded read the cash, cash_unknown never has one;
        # only a funded plan names its intent.
        sa.CheckConstraint(
            "(outcome = 'funded' AND reason = 'reserved' AND intent_id IS NOT NULL"
            " AND cash_krw IS NOT NULL AND cash_read_at IS NOT NULL"
            " AND reserved_krw IS NOT NULL AND available_krw IS NOT NULL)"
            " OR (outcome = 'not_funded'"
            " AND reason IN ('insufficient_cash', 'behind_unfunded_higher_rank')"
            " AND intent_id IS NULL AND cash_krw IS NOT NULL"
            " AND cash_read_at IS NOT NULL AND reserved_krw IS NOT NULL"
            " AND available_krw IS NOT NULL)"
            " OR (outcome = 'cash_unknown'"
            " AND reason IN ('cash_read_failed', 'cash_field_missing',"
            " 'cash_value_invalid', 'cash_stale')"
            " AND intent_id IS NULL AND cash_krw IS NULL AND cash_read_at IS NULL"
            " AND reserved_krw IS NULL AND available_krw IS NULL)",
            name="ck_level_plan_funding_outcome",
        ),
        schema="review",
    )
    op.create_index(
        "ix_level_plan_funding_account_decided",
        "level_plan_funding_decisions",
        ["account_ref", sa.text("decided_at DESC"), sa.text("id DESC")],
        schema="review",
    )
    op.create_index(
        "ix_level_plan_funding_plan",
        "level_plan_funding_decisions",
        ["plan_id", sa.text("id DESC")],
        schema="review",
    )
    # expand-contract: contract-step 8027
    op.execute("""
        CREATE FUNCTION review.reject_level_plan_funding_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'level plan funding decisions are append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8027
    op.execute("""
        CREATE TRIGGER trg_level_plan_funding_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.level_plan_funding_decisions
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_level_plan_funding_mutation();
    """)
    # Project rule 18: grant the app role object by object, only if it exists. The
    # identity sequence needs USAGE for the app's inserts.
    # expand-contract: contract-step 8027
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.level_plan_funding_decisions TO at_app;
                GRANT USAGE ON SEQUENCE review.level_plan_funding_decisions_id_seq
                    TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.level_plan_funding_decisions IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.level_plan_funding_decisions) THEN
                RAISE EXCEPTION
                    'cannot downgrade with stored level plan funding decisions';
            END IF;
        END
        $$;
    """)
    op.drop_table("level_plan_funding_decisions", schema="review")
    op.execute("DROP FUNCTION review.reject_level_plan_funding_mutation()")

"""hk 8471: record board order requests built from level plans.

Revision ID: 20261205_hk8471_order_requests
Revises: 20261205_hk8469_board_channel

One request row is the idempotency claim of a ``request_id``: a live account
request names the board-channel order proposal it created, a mock account
request names our reference of the one send through an existing mock path. One
result row per request records the publication or send outcome; a request
without one is unresolved.

Additive only: two new tables, one trigger function, a conditional ``at_app``
grant (SELECT, INSERT). UPDATE, DELETE and TRUNCATE are rejected for every role.
Downgrade refuses while any request row exists.
"""

# expand-contract: expand-step 8471

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261205_hk8471_order_requests"
down_revision: str | Sequence[str] | None = "20261205_hk8469_board_channel"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The closed vocabularies below are repeated by
    # ``app.services.order_requests.vocabulary``; a test pins them.
    op.create_table(
        "order_requests",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("plan_id", sa.BigInteger(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("account_type", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("limit_price", sa.Numeric(), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("strategy", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=True),
        sa.Column("mock_ref", sa.Text(), nullable=True),
        sa.Column("order_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # One account vocabulary per type; a live row names its proposal, a mock
        # row names our send reference, never both.
        sa.CheckConstraint(
            "(account_type = 'live'"
            " AND account IN ('kis_live', 'toss_live', 'upbit')"
            " AND proposal_id IS NOT NULL AND mock_ref IS NULL)"
            " OR (account_type = 'mock'"
            " AND account IN ('kis_mock', 'kiwoom_mock', 'kiwoom_mock_us',"
            " 'alpaca_paper')"
            " AND proposal_id IS NULL AND mock_ref IS NOT NULL)",
            name="ck_order_requests_account",
        ),
        sa.CheckConstraint("side IN ('buy', 'sell')", name="ck_order_requests_side"),
        sa.CheckConstraint(
            "limit_price > 0 AND quantity > 0", name="ck_order_requests_terms"
        ),
        sa.CheckConstraint(
            "starts_with(strategy, 'level_plan.')", name="ck_order_requests_strategy"
        ),
        sa.CheckConstraint(
            "starts_with(requested_by, 'board:')",
            name="ck_order_requests_requested_by",
        ),
        schema="review",
    )
    op.create_index(
        "ix_order_requests_plan",
        "order_requests",
        ["plan_id", sa.text("created_at DESC")],
        schema="review",
    )
    op.create_table(
        "order_request_results",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "request_id",
            sa.Text(),
            sa.ForeignKey("review.order_requests.request_id"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("detail", postgresql.JSONB(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("request_id", name="uq_order_request_results_request"),
        sa.CheckConstraint(
            "(kind = 'dispatch' AND outcome IN"
            " ('pending_operator_approval', 'not_published', 'unresolved'))"
            " OR (kind = 'mock_send'"
            " AND outcome IN ('accepted', 'rejected', 'uncertain'))",
            name="ck_order_request_results_outcome",
        ),
        schema="review",
    )
    # expand-contract: contract-step 8471
    op.execute("""
        CREATE FUNCTION review.reject_order_request_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'order requests are append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8471
    op.execute("""
        CREATE TRIGGER trg_order_requests_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_requests
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_order_request_mutation();
    """)
    # expand-contract: contract-step 8471
    op.execute("""
        CREATE TRIGGER trg_order_request_results_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_request_results
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_order_request_mutation();
    """)
    # Project rule 18: grant the app role object by object, only if it exists.
    # expand-contract: contract-step 8471
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.order_requests TO at_app;
                GRANT SELECT, INSERT ON review.order_request_results TO at_app;
                GRANT USAGE ON SEQUENCE review.order_request_results_id_seq
                    TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE review.order_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.order_requests) THEN
                RAISE EXCEPTION 'cannot downgrade with stored order requests';
            END IF;
        END
        $$;
    """)
    op.drop_table("order_request_results", schema="review")
    op.drop_table("order_requests", schema="review")
    op.execute("DROP FUNCTION review.reject_order_request_mutation()")

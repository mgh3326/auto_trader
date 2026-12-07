"""hk 8543: the board order draft box (versions and lifecycle events).

One row is one draft version: ``draft_key`` is the stable identity of the
candidate, ``version`` counts 1..n per key. A save of an existing key writes the
next version and a ``superseded`` event for the previous one in the same
transaction. Saving has no side effect: no order, proposal, send intent,
reservation or ledger row exists in this module.

Additive only: two new tables, one trigger function, conditional ``at_app``
grants (SELECT, INSERT). UPDATE, DELETE and TRUNCATE are rejected for every
role. Downgrade refuses while any draft or event row exists.
"""

# expand-contract: expand-step 8543

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261207_hk8543_order_drafts"
down_revision: str | Sequence[str] | None = "20261205_hk8500_upbit_level"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The closed vocabularies below are repeated by
# ``app.services.order_drafts.vocabulary``; a test pins the two copies.
_KINDS = "'buy','add_on','reduce','cash_raise'"
_ACCOUNT_MODES = (
    "'kis_live','toss_live','upbit_live','kis_mock','kiwoom_mock',"
    "'kiwoom_mock_us','alpaca_paper','nh_mock','kis_futures_mock'"
)
_MARKETS = "'kr','kr_nxt','us','us_day','upbit','binance'"
_SESSIONS = (
    "'krx_regular','nxt_pre','nxt_after','us_pre','us_regular','us_post',"
    "'us_day','crypto_24h'"
)
_SOURCES = "'dots','design_session','generator'"
_EVENT_KINDS = "'withdrawn','superseded'"


def upgrade() -> None:
    op.create_table(
        "order_drafts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("draft_key", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("account_mode", sa.Text(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("session", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        # A reserved word, so the raw SQL always quotes it.
        sa.Column("trigger", postgresql.JSONB(), nullable=True),
        sa.Column("limit_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=True),
        sa.Column("max_notional", sa.Numeric(38, 12), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("target_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("stop_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("reduce_basis", sa.Text(), nullable=True),
        sa.Column("quote_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("quote_observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("group_key", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_ref", postgresql.JSONB(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("draft_key", "version", name="uq_order_drafts_key_version"),
        sa.CheckConstraint("version >= 1", name="ck_order_drafts_version"),
        sa.CheckConstraint(f"kind IN ({_KINDS})", name="ck_order_drafts_kind"),
        sa.CheckConstraint(
            f"account_mode IN ({_ACCOUNT_MODES})",
            name="ck_order_drafts_account_mode",
        ),
        sa.CheckConstraint(f"market IN ({_MARKETS})", name="ck_order_drafts_market"),
        sa.CheckConstraint(f"session IN ({_SESSIONS})", name="ck_order_drafts_session"),
        sa.CheckConstraint("side IN ('buy','sell')", name="ck_order_drafts_side"),
        # A buy-ish draft is a buy; a reduce/cash-raise draft is a sell.
        sa.CheckConstraint(
            "(kind IN ('buy','add_on') AND side = 'buy')"
            " OR (kind IN ('reduce','cash_raise') AND side = 'sell')",
            name="ck_order_drafts_kind_side",
        ),
        sa.CheckConstraint(
            "quantity IS NOT NULL OR max_notional IS NOT NULL",
            name="ck_order_drafts_size",
        ),
        sa.CheckConstraint(
            "quantity IS NULL OR quantity > 0", name="ck_order_drafts_quantity"
        ),
        sa.CheckConstraint(
            "max_notional IS NULL OR max_notional > 0",
            name="ck_order_drafts_max_notional",
        ),
        sa.CheckConstraint(
            "(limit_price IS NULL OR limit_price > 0)"
            " AND (target_price IS NULL OR target_price > 0)"
            " AND (stop_price IS NULL OR stop_price > 0)"
            " AND (quote_price IS NULL OR quote_price > 0)",
            name="ck_order_drafts_prices",
        ),
        sa.CheckConstraint(
            "(quote_price IS NULL) = (quote_observed_at IS NULL)",
            name="ck_order_drafts_quote_pair",
        ),
        sa.CheckConstraint(
            "kind IN ('buy','add_on')"
            " OR (reduce_basis IS NOT NULL AND length(reduce_basis) > 0)",
            name="ck_order_drafts_reduce_basis",
        ),
        sa.CheckConstraint(f"source IN ({_SOURCES})", name="ck_order_drafts_source"),
        sa.CheckConstraint(
            "length(draft_key) BETWEEN 1 AND 128 AND length(group_key) BETWEEN 1 AND 128",
            name="ck_order_drafts_keys",
        ),
        sa.CheckConstraint(
            "length(created_by) BETWEEN 1 AND 128", name="ck_order_drafts_created_by"
        ),
        schema="review",
    )
    op.create_index(
        "ix_order_drafts_group",
        "order_drafts",
        ["group_key", "draft_key"],
        schema="review",
    )
    op.create_table(
        "order_draft_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("draft_key", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["draft_key", "version"],
            ["review.order_drafts.draft_key", "review.order_drafts.version"],
            name="fk_order_draft_events_version",
        ),
        sa.CheckConstraint(
            f"kind IN ({_EVENT_KINDS})", name="ck_order_draft_events_kind"
        ),
        sa.CheckConstraint(
            "length(actor) BETWEEN 1 AND 128", name="ck_order_draft_events_actor"
        ),
        schema="review",
    )
    # expand-contract: contract-step 8543
    op.execute("""
        CREATE FUNCTION review.reject_order_draft_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'order drafts are append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8543
    op.execute("""
        CREATE TRIGGER trg_order_drafts_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_drafts
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_order_draft_mutation();
    """)
    # expand-contract: contract-step 8543
    op.execute("""
        CREATE TRIGGER trg_order_draft_events_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_draft_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_order_draft_mutation();
    """)
    # Project rule 18: grant the app role object by object, only if it exists.
    # expand-contract: contract-step 8543
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.order_drafts TO at_app;
                GRANT SELECT, INSERT ON review.order_draft_events TO at_app;
                GRANT USAGE ON SEQUENCE review.order_drafts_id_seq TO at_app;
                GRANT USAGE ON SEQUENCE review.order_draft_events_id_seq TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.order_drafts, review.order_draft_events"
        " IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.order_drafts)
                OR EXISTS (SELECT FROM review.order_draft_events) THEN
                RAISE EXCEPTION 'cannot downgrade with stored order drafts';
            END IF;
        END
        $$;
    """)
    op.drop_table("order_draft_events", schema="review")
    op.drop_table("order_drafts", schema="review")
    op.execute("DROP FUNCTION review.reject_order_draft_mutation()")

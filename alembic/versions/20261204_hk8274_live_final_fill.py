"""hk 8274: record the broker-confirmed final cumulative fill of a live KIS order.

Revision ID: 20261204_hk8274_final_fill
Revises: 20261203_hk8219_kis_live_intent

A live KIS order of an E1 level plan intent counts as settled only when a complete
exact-order/day broker inquiry gave its final cumulative executed quantity (zero
included) and that quantity agreed with ``execution_ledger_in_effect`` (rule A,
hk task 8274). This table records that fact once, where it is known; readers check
the ledger again before they trust it. A cancel ACK never writes a row.

Additive only: one new table, one trigger function, a conditional ``at_app`` grant
(SELECT, INSERT). UPDATE, DELETE and TRUNCATE are rejected for every role.
Downgrade refuses while any evidence row exists.
"""

# expand-contract: expand-step 8274

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261204_hk8274_final_fill"
down_revision: str | Sequence[str] | None = "20261203_hk8219_kis_live_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "kis_live_final_fill_evidence",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        # The E1 submit key of the order root the fact settles.
        sa.Column("root_key", sa.Text(), nullable=False),
        sa.Column("order_no", sa.Text(), nullable=False),
        sa.Column("order_day", sa.Date(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("ordered_qty", sa.BigInteger(), nullable=False),
        sa.Column("final_filled_qty", sa.BigInteger(), nullable=False),
        sa.Column("ledger_filled_qty", sa.BigInteger(), nullable=False),
        sa.Column("inquiry_rows", sa.Integer(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("side IN ('buy', 'sell')", name="ck_kis_live_final_side"),
        sa.CheckConstraint(
            "ordered_qty > 0 AND final_filled_qty >= 0"
            " AND final_filled_qty <= ordered_qty",
            name="ck_kis_live_final_qty",
        ),
        # Written only when the broker and the ledger agree.
        sa.CheckConstraint(
            "ledger_filled_qty = final_filled_qty", name="ck_kis_live_final_agrees"
        ),
        sa.CheckConstraint("inquiry_rows >= 1", name="ck_kis_live_final_rows"),
        sa.UniqueConstraint(
            "root_key", "order_no", "order_day", name="uq_kis_live_final_order"
        ),
        schema="review",
    )
    # expand-contract: contract-step 8274
    op.execute("""
        CREATE FUNCTION review.reject_kis_live_final_fill_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'kis live final fill evidence is append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8274
    op.execute("""
        CREATE TRIGGER trg_kis_live_final_fill_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.kis_live_final_fill_evidence
        FOR EACH STATEMENT
        EXECUTE FUNCTION review.reject_kis_live_final_fill_mutation();
    """)
    # Project rule 18: grant the app role object by object, only if it exists.
    # expand-contract: contract-step 8274
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.kis_live_final_fill_evidence TO at_app;
                GRANT USAGE ON SEQUENCE review.kis_live_final_fill_evidence_id_seq
                    TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE review.kis_live_final_fill_evidence IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.kis_live_final_fill_evidence) THEN
                RAISE EXCEPTION
                    'cannot downgrade with stored kis live final fill evidence';
            END IF;
        END
        $$;
    """)
    op.drop_table("kis_live_final_fill_evidence", schema="review")
    op.execute("DROP FUNCTION review.reject_kis_live_final_fill_mutation()")

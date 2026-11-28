"""hk 7195: keep 9-decimal Alpaca crypto quantities exactly (ledger scale 8 -> 18).

Additive precision change on ``review.alpaca_paper_order_ledger``. The five
quantity and price columns that can carry broker crypto values were
``Numeric(20, 8)``; Alpaca crypto quantities have 9 decimals, so a fill of
0.000698249 BTC was stored as 0.00069825. They are widened to
``Numeric(38, 18)``, the scale the same table already uses for
``fee_amount`` and ``net_received_qty`` (hk 6784).

* Widening keeps every existing value: ``p - s`` goes from 12 to 20, so no
  stored value changes.
* No new object is created, so no ``at_app`` grant is needed (hard rule 18).
* ``requested_notional`` is money, not a quantity or price, and is unchanged.
* Downgrade refuses while any row has a nonzero digit beyond 8 decimals in a
  widened column, or a magnitude that ``Numeric(20, 8)`` cannot hold. The guard
  is a single DO block, so a refused downgrade narrows nothing.

Revision ID: 20261129_hk7195_alpaca_qty
Revises: 20261128_hk7119_loss_freeze
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261129_hk7195_alpaca_qty"
down_revision: str | Sequence[str] | None = "20261128_hk7119_loss_freeze"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "requested_qty",
        schema="review",
        existing_type=sa.Numeric(20, 8),
        type_=sa.Numeric(38, 18),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "requested_price",
        schema="review",
        existing_type=sa.Numeric(20, 8),
        type_=sa.Numeric(38, 18),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "filled_qty",
        schema="review",
        existing_type=sa.Numeric(20, 8),
        type_=sa.Numeric(38, 18),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "filled_avg_price",
        schema="review",
        existing_type=sa.Numeric(20, 8),
        type_=sa.Numeric(38, 18),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "qty_delta",
        schema="review",
        existing_type=sa.Numeric(20, 8),
        type_=sa.Numeric(38, 18),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Refuse before narrowing: a row that would lose digits or overflow
    # Numeric(20, 8) aborts the whole transaction with no column changed.
    # expand-contract: contract-step 7195
    op.execute(
        """
        DO $$
        DECLARE refused integer;
        BEGIN
            SELECT count(*) INTO refused
              FROM review.alpaca_paper_order_ledger
             WHERE (requested_qty IS NOT NULL
                    AND (requested_qty <> round(requested_qty, 8)
                         OR abs(requested_qty) >= 1000000000000))
                OR (requested_price IS NOT NULL
                    AND (requested_price <> round(requested_price, 8)
                         OR abs(requested_price) >= 1000000000000))
                OR (filled_qty IS NOT NULL
                    AND (filled_qty <> round(filled_qty, 8)
                         OR abs(filled_qty) >= 1000000000000))
                OR (filled_avg_price IS NOT NULL
                    AND (filled_avg_price <> round(filled_avg_price, 8)
                         OR abs(filled_avg_price) >= 1000000000000))
                OR (qty_delta IS NOT NULL
                    AND (qty_delta <> round(qty_delta, 8)
                         OR abs(qty_delta) >= 1000000000000));
            IF refused > 0 THEN
                RAISE EXCEPTION USING MESSAGE = 'refusing downgrade: ' || refused::text || ' row(s) hold a quantity or price that Numeric(20, 8) cannot represent exactly; widened precision is kept';
            END IF;
        END
        $$
        """
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "requested_qty",
        schema="review",
        existing_type=sa.Numeric(38, 18),
        type_=sa.Numeric(20, 8),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "requested_price",
        schema="review",
        existing_type=sa.Numeric(38, 18),
        type_=sa.Numeric(20, 8),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "filled_qty",
        schema="review",
        existing_type=sa.Numeric(38, 18),
        type_=sa.Numeric(20, 8),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "filled_avg_price",
        schema="review",
        existing_type=sa.Numeric(38, 18),
        type_=sa.Numeric(20, 8),
        existing_nullable=True,
    )
    # expand-contract: contract-step 7195
    op.alter_column(
        "alpaca_paper_order_ledger",
        "qty_delta",
        schema="review",
        existing_type=sa.Numeric(38, 18),
        type_=sa.Numeric(20, 8),
        existing_nullable=True,
    )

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
  widened column, or a magnitude that ``Numeric(20, 8)`` cannot hold. Refusing
  keeps the downgrade from silently rounding stored fills.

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

_TABLE = "alpaca_paper_order_ledger"
_WIDENED_COLUMNS: tuple[str, ...] = (
    "requested_qty",
    "requested_price",
    "filled_qty",
    "filled_avg_price",
    "qty_delta",
)
# Numeric(20, 8) holds |x| < 10**12 with 8 decimal places.
_OLD_MAX_MAGNITUDE = 10**12


def upgrade() -> None:
    for column in _WIDENED_COLUMNS:
        op.alter_column(
            _TABLE,
            column,
            schema="review",
            existing_type=sa.Numeric(20, 8),
            type_=sa.Numeric(38, 18),
            existing_nullable=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    off_scale = " OR ".join(
        f"({c} IS NOT NULL AND {c} <> round({c}, 8))" for c in _WIDENED_COLUMNS
    )
    too_large = " OR ".join(
        f"({c} IS NOT NULL AND abs({c}) >= {_OLD_MAX_MAGNITUDE})"
        for c in _WIDENED_COLUMNS
    )
    refused = bind.execute(
        sa.text(
            f"SELECT count(*) FROM review.{_TABLE} WHERE ({off_scale}) OR ({too_large})"
        )
    ).scalar_one()
    if refused:
        raise RuntimeError(
            f"refusing downgrade: {refused} row(s) hold a quantity or price that "
            "Numeric(20, 8) cannot represent exactly; widened precision is kept"
        )
    for column in _WIDENED_COLUMNS:
        op.alter_column(
            _TABLE,
            column,
            schema="review",
            existing_type=sa.Numeric(38, 18),
            type_=sa.Numeric(20, 8),
            existing_nullable=True,
        )

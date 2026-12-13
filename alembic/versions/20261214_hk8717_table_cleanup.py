"""Drop retired H5 state tables after preserving their data in a dump.

Revision ID: 20261214_hk8717_table_cleanup
Revises: 20261214_hk8932_zone_ladder
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261214_hk8717_table_cleanup"
down_revision: str | Sequence[str] | None = "20261214_hk8932_zone_ladder"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Do not discard a held position or an unresolved send fence if one remains.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM review.binance_h5_signals
                WHERE state IN ('entry_reserved', 'holding', 'uncertain')
            ) OR EXISTS (
                SELECT 1 FROM review.binance_h5_intents
                WHERE state IN ('reserved', 'sending', 'acknowledged', 'uncertain')
            ) THEN
                RAISE EXCEPTION 'refusing to drop H5 state with an open position or unresolved intent'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
        """
    )
    # H5 was retired in hk 6457. Intents hold the only FK into signals.
    op.drop_table("binance_h5_intents", schema="review")
    op.drop_table("binance_h5_nav_samples", schema="review")
    op.drop_table("binance_h5_opportunities", schema="review")
    op.drop_table("binance_h5_lane_state", schema="review")
    op.drop_table("binance_h5_signals", schema="review")


def downgrade() -> None:
    raise RuntimeError(
        "Cannot restore dropped H5 data with downgrade; restore the pre-upgrade pg_dump"
    )

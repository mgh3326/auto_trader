"""hk 8469: per-proposal approval channel (telegram | board).

Revision ID: 20261205_hk8469_board_channel
Revises: 20261205_hk8288_kis_live_nxt

Additive: one nullable column on ``review.order_proposals``. NULL reads as
``telegram`` so every existing row keeps its behaviour. Downgrade refuses
while a ``board`` row exists so the channel record is never silently lost.
"""

# expand-contract: contract-step 8469
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261205_hk8469_board_channel"
down_revision: str | Sequence[str] | None = "20261205_hk8288_kis_live_nxt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE review.order_proposals ADD COLUMN approval_channel TEXT")
    op.execute(
        "ALTER TABLE review.order_proposals ADD CONSTRAINT "
        "order_proposals_approval_channel CHECK ("
        "approval_channel IS NULL OR approval_channel IN ('telegram','board'))"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM review.order_proposals
                WHERE approval_channel = 'board'
            ) THEN
                RAISE EXCEPTION
                    'hk 8469 downgrade refused: board-channel proposals exist';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        "ALTER TABLE review.order_proposals DROP CONSTRAINT "
        "order_proposals_approval_channel"
    )
    op.execute("ALTER TABLE review.order_proposals DROP COLUMN approval_channel")

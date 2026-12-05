"""hk 8469: per-proposal approval channel (telegram | board).

Revision ID: 20261205_hk8469_board_channel
Revises: 20261205_hk8288_kis_live_nxt

Additive: one nullable column on ``review.order_proposals``. NULL reads as
``telegram`` so every existing row keeps its behaviour. Downgrade refuses
while a ``board`` row exists so the channel record is never silently lost.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261205_hk8469_board_channel"
down_revision: str | Sequence[str] | None = "20261205_hk8288_kis_live_nxt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "order_proposals",
        sa.Column("approval_channel", sa.Text(), nullable=True),
        schema="review",
    )
    op.create_check_constraint(
        "order_proposals_approval_channel",
        "order_proposals",
        "approval_channel IS NULL OR approval_channel IN ('telegram','board')",
        schema="review",
    )


def downgrade() -> None:
    # Hold writers off between the board-row guard and the drop.
    op.execute("LOCK TABLE review.order_proposals IN ACCESS EXCLUSIVE MODE")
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
    op.drop_constraint(
        "order_proposals_approval_channel",
        "order_proposals",
        schema="review",
        type_="check",
    )
    op.drop_column("order_proposals", "approval_channel", schema="review")

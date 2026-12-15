"""Index the bounded level-plan mock journal read.

Revision ID: 20261215_hk9047_lpm_reads
Revises: 20261214_hk9039_barlab_swingread
Create Date: 2026-12-15
"""

from alembic import op

revision = "20261215_hk9047_lpm_reads"
down_revision = "20261214_hk9039_barlab_swingread"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_mock_strategy_episode_scope",
        "mock_strategy_orders",
        ["venue", "account_ref", "episode_id"],
        schema="review",
    )
    op.create_index(
        "ix_mock_strategy_terminal_scope",
        "mock_strategy_orders",
        ["venue", "account_ref", "status", "closed_at"],
        schema="review",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_mock_strategy_terminal_scope",
        table_name="mock_strategy_orders",
        schema="review",
    )
    op.drop_index(
        "ix_mock_strategy_episode_scope",
        table_name="mock_strategy_orders",
        schema="review",
    )

"""Unify the current main and hk 7316 migration heads (no schema change).

Revision ID: 20261129_merge_7315_7316_heads
Revises: 20261129_hk7315_merge_heads, 20261129_merge_hk7326_hk7360
Create Date: 2026-11-29
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261129_merge_7315_7316_heads"
down_revision = ("20261129_hk7315_merge_heads", "20261129_merge_hk7326_hk7360")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

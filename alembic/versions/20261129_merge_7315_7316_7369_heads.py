"""Unify the PR study and current main migration heads (no schema change).

Revision ID: 20261129_merge_7315_7316_7369_heads
Revises: 20261129_hk7369_usdm_income, 20261129_merge_7315_7316_heads
Create Date: 2026-11-29
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261129_merge_7315_7316_7369_heads"
down_revision = (
    "20261129_hk7369_usdm_income",
    "20261129_merge_7315_7316_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

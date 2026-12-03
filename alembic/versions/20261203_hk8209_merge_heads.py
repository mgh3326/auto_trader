"""Merge the hk 8200, hk 8202 and hk 8203 heads (no schema change).

Revision ID: 20261203_hk8209_merge_heads
Revises: 20261202_hk8203_mover_grants, 20261203_hk8200_kofia_freesis, 20261203_hk8202_toss_ai_repair
Create Date: 2026-12-03

#2929 (hk 8202), #2928 (hk 8200) and #2930 (hk 8203) each added a migration on
20261202_hk8063_reduce_intent and all three merged, so main has three heads.
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261203_hk8209_merge_heads"
down_revision = (
    "20261202_hk8203_mover_grants",
    "20261203_hk8200_kofia_freesis",
    "20261203_hk8202_toss_ai_repair",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

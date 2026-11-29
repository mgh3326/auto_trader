"""Merge the hk 7315 merge revision and the hk 7369 USD-M income head (no schema change).

Revision ID: 20261129_hk7402_merge_heads2
Revises: 20261129_hk7315_merge_heads, 20261129_hk7369_usdm_income
Create Date: 2026-11-29

#2777 (hk 7315) joined the hk7326/hk7360 heads, and #2770 (hk 7369) landed a
migration on those same two parents, so main had two heads again.
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261129_hk7402_merge_heads2"
down_revision = ("20261129_hk7315_merge_heads", "20261129_hk7369_usdm_income")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

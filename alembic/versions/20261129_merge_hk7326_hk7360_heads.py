"""Merge the hk 7326 and hk 7360 migration heads (no schema change).

Revision ID: 20261129_merge_hk7326_hk7360
Revises: 20261129_hk7326_dbsec_md, 20261129_hk7360_us_pfwd
Create Date: 2026-11-29

Both additive migrations share hk 7314 as their parent. This empty merge lets
`alembic upgrade head` and head-only consumers see one repository head.
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261129_merge_hk7326_hk7360"
down_revision = ("20261129_hk7326_dbsec_md", "20261129_hk7360_us_pfwd")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

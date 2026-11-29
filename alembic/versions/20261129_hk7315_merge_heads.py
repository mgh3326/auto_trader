"""Merge the hk7326 DB securities and hk7360 US premarket-forward heads (no schema change).

Revision ID: 20261129_hk7315_merge_heads
Revises: 20261129_hk7326_dbsec_md, 20261129_hk7360_us_pfwd
Create Date: 2026-11-29

#2771 (hk 7326) and #2779 (hk 7360) each added a migration on 20261129_hk7314_mock_signal,
so main had two heads. Both released revisions keep their ancestry; this empty merge
revision joins them so `alembic upgrade head` applies whichever side a database is missing.
"""

from alembic import op  # noqa: F401  (required module shape for the migration lint)

revision = "20261129_hk7315_merge_heads"
down_revision = ("20261129_hk7326_dbsec_md", "20261129_hk7360_us_pfwd")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Merge point only."""


def downgrade() -> None:
    """Merge point only."""

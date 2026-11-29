"""merge the hk 7326 DB securities and hk 7360 US pre-market forward heads

Revision ID: 20261129_hk7402_merge_heads
Revises: 20261129_hk7326_dbsec_md, 20261129_hk7360_us_pfwd
Create Date: 2026-11-29 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op  # noqa: F401  (required module shape for the migration lint)

# revision identifiers, used by Alembic.
revision: str = "20261129_hk7402_merge_heads"
down_revision: str | Sequence[str] | None = (
    "20261129_hk7326_dbsec_md",
    "20261129_hk7360_us_pfwd",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass

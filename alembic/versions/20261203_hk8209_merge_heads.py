"""hk 8209: merge the three heads left on main by #2928 (hk 8200), #2929 (hk 8202) and #2930 (hk 8203).

No schema change; it only joins the branches so `alembic upgrade head` has one target.

Revision ID: 20261203_hk8209_merge_heads
Revises: 20261202_hk8203_mover_grants, 20261203_hk8200_kofia_freesis, 20261203_hk8202_toss_ai_repair
Create Date: 2026-12-03 13:12:10.545755

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261203_hk8209_merge_heads"
down_revision: str | Sequence[str] | None = (
    "20261202_hk8203_mover_grants",
    "20261203_hk8200_kofia_freesis",
    "20261203_hk8202_toss_ai_repair",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass

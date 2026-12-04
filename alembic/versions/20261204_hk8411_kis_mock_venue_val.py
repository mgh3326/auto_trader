"""hk 8411: validate the widened journal venue CHECK.

Revision ID: 20261204_hk8411_venue_val
Revises: 20261204_hk8411_kis_mock_venue

The replacement CHECK is added ``NOT VALID`` by the previous revision so the
journal is not scanned under ``ACCESS EXCLUSIVE`` there; this revision validates
it in its own transaction.
"""

# expand-contract: contract-step 8411
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261204_hk8411_venue_val"
down_revision: str | Sequence[str] | None = "20261204_hk8411_kis_mock_venue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Commit the preceding transactional DDL and revision stamp before scanning.
    # PostgreSQL runs this idempotent VALIDATE in its own statement transaction.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TABLE review.mock_strategy_orders VALIDATE CONSTRAINT paper_demo_venue"
        )


def downgrade() -> None:
    # The CHECK is NOT VALID again on the way back; the previous revision drops it.
    pass

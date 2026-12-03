"""hk 7850: validate the widened scoring holdings CHECK (contract step).

Revision ID: 20261201_hk7850_usdm_hold_val
Revises: 20261201_hk7850_usdm_holdings

The parent revision adds the broker/market CHECK as **NOT VALID**, so its
``ALTER TABLE`` only changed the catalog. This revision runs the scan that
makes it an enforced constraint, in a lock that permits ordinary reads and
writes (``VALIDATE CONSTRAINT`` takes SHARE UPDATE EXCLUSIVE, not ACCESS
EXCLUSIVE). The constraint is named exactly as the parent created it.

Downgrade is a no-op: PostgreSQL has no way to put a validated CHECK back
into ``NOT VALID`` state, and the parent revision's downgrade drops the
constraint outright before it restores the previous vocabulary. Re-adding it
as NOT VALID here would cost another lock and another scan for no state
change.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261201_hk7850_usdm_hold_val"
down_revision: str | Sequence[str] | None = "20261201_hk7850_usdm_holdings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Validate the broker/market CHECK added NOT VALID by the parent."""
    # expand-contract: contract-step 7850
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings VALIDATE CONSTRAINT "
        "ck_candidate_scoring_holdings_broker_market"
    )


def downgrade() -> None:
    """Nothing to undo: a validated CHECK cannot be returned to NOT VALID."""
    pass

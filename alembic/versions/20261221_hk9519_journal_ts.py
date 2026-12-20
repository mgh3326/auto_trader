"""Add the journal row update time used as the legacy stop-fill anchor (hk 9519).

Stop legs written before hk 8790 carry neither ``first_stop_fill_observed_at``
nor ``fill_observed_at``. ``stop_cooldown_until`` falls back to the journal
row's own database time, so the table gains ``updated_at``. Existing rows take
the migration transaction time, which is never earlier than a recorded fill:
the cooldown stays at least 24 hours from the fill. No stored value is rewritten.

Revision ID: 20261221_hk9519_journal_ts
Revises: 20261217_hk9273_noretention
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261221_hk9519_journal_ts"
down_revision: str | Sequence[str] | None = "20261217_hk9273_noretention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "mock_strategy_orders",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        schema="review",
    )


def downgrade() -> None:
    # expand-contract: contract-step 9519
    op.drop_column("mock_strategy_orders", "updated_at", schema="review")

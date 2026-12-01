"""hk 7850: admit broker 'binance-usdm' in scoring holdings (expand).

Revision ID: 20261201_hk7850_usdm_holdings
Revises: 20261201_hk7807_intraday_events

The ``review.candidate_scoring_holdings`` broker/market CHECK gains
``(broker = 'binance-usdm' AND market = 'binance')`` for the P4 live pilot
USD-M position snapshots the hk 7786 writer stores.

The constraint is added **NOT VALID**, so PostgreSQL takes its ACCESS
EXCLUSIVE lock only for the catalog change and does not scan the existing
rows while holding it. The scan is a separate step: the follow-up revision
``20261201_hk7850_usdm_holdings_val`` runs ``VALIDATE CONSTRAINT``, which
takes only SHARE UPDATE EXCLUSIVE and does not block ordinary reads or
writes. Do not fold the validation back into this revision.

Downgrade restores the previous vocabulary and refuses while any
binance-usdm row exists: the old CHECK would reject rows the application can
no longer write after a downgrade. It is the emergency path, so it pays the
validation scan the forward path avoids.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261201_hk7850_usdm_holdings"
down_revision: str | Sequence[str] | None = "20261201_hk7807_intraday_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Widen the broker/market CHECK without scanning the table under lock."""
    # expand-contract: contract-step 7850
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "DROP CONSTRAINT IF EXISTS ck_candidate_scoring_holdings_broker_market"
    )
    # expand-contract: contract-step 7850
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "ADD CONSTRAINT ck_candidate_scoring_holdings_broker_market CHECK "
        "((broker IN ('kis', 'toss') AND market IN ('kr', 'us')) "
        "OR (broker = 'upbit' AND market = 'crypto') "
        "OR (broker = 'binance-usdm' AND market = 'binance')) NOT VALID"
    )


def downgrade() -> None:
    """Restore the previous vocabulary (refuses while binance-usdm rows exist)."""
    op.execute("LOCK TABLE review.candidate_scoring_holdings IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT FROM review.candidate_scoring_holdings
                       WHERE broker = 'binance-usdm') THEN
                RAISE EXCEPTION 'cannot downgrade with binance-usdm scoring holdings';
            END IF;
        END $$
        """
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "DROP CONSTRAINT IF EXISTS ck_candidate_scoring_holdings_broker_market"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "ADD CONSTRAINT ck_candidate_scoring_holdings_broker_market CHECK "
        "((broker IN ('kis', 'toss') AND market IN ('kr', 'us')) "
        "OR (broker = 'upbit' AND market = 'crypto')) NOT VALID"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "VALIDATE CONSTRAINT ck_candidate_scoring_holdings_broker_market"
    )

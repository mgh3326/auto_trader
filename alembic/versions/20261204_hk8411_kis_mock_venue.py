"""hk 8411: the mock strategy journal accepts the KIS mock venue.

Revision ID: 20261204_hk8411_kis_mock_venue
Revises: 20261204_hk8354_toss_live_intent

``review.mock_strategy_orders`` carries the journal of the level-plan mock
executor (hk 8211/8212). Its ``venue`` CHECK listed only the paper/demo venues;
the KIS official-mock account is a new venue (``kis_mock``) of the same journal,
so the CHECK is replaced with the old list plus that value. No column, index,
grant or trigger changes.

The constraint is found by definition, not by name: a CHECK created with an
already-prefixed name can pick up the naming convention twice, so a name-based
``DROP ... IF EXISTS`` can silently match nothing.

Downgrade refuses while any row uses the new venue (the older CHECK would reject
it, and the row is the only record of that order).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261204_hk8411_kis_mock_venue"
down_revision: str | Sequence[str] | None = "20261204_hk8354_toss_live_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VENUES = (
    "alpaca_paper",
    "alpaca_paper_crypto",
    "binance_spot_demo",
    "binance_futures_demo",
)


def _replace_venue_check(venues: Sequence[str]) -> None:
    # expand-contract: contract-step 8411
    op.execute(
        """
        DO $$
        DECLARE c record;
        BEGIN
            FOR c IN
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'review.mock_strategy_orders'::regclass
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) LIKE '%venue IN (%'
            LOOP
                EXECUTE format(
                    'ALTER TABLE review.mock_strategy_orders DROP CONSTRAINT %I',
                    c.conname
                );
            END LOOP;
        END $$;
        """
    )
    values = ", ".join(f"'{venue}'" for venue in venues)
    # expand-contract: contract-step 8411
    op.execute(
        "ALTER TABLE review.mock_strategy_orders "
        f"ADD CONSTRAINT paper_demo_venue CHECK (venue IN ({values}))"
    )


def upgrade() -> None:
    _replace_venue_check((*_VENUES, "kis_mock"))


def downgrade() -> None:
    # expand-contract: contract-step 8411
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM review.mock_strategy_orders WHERE venue = 'kis_mock'
            ) THEN
                RAISE EXCEPTION
                    'hk 8411: kis_mock journal rows exist; downgrade refused';
            END IF;
        END $$;
        """
    )
    _replace_venue_check(_VENUES)

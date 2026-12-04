"""hk 8411: the mock strategy journal accepts the KIS mock venue.

Revision ID: 20261204_hk8411_kis_mock_venue
Revises: 20261204_hk8354_toss_live_intent

``review.mock_strategy_orders`` carries the journal of the level-plan mock
executor (hk 8211/8212). Its ``venue`` CHECK listed only the paper/demo venues;
the KIS official-mock account is a new venue (``kis_mock``) of the same journal,
so the CHECK is replaced with the old list plus that value. No column, index,
grant or trigger changes.

The old constraint is found by what it *is*, not by the SQL spelling it was
written with: PostgreSQL stores and deparses a multi-value ``venue IN (...)``
as ``venue = ANY (ARRAY[...])``, so matching the original text finds nothing and
would leave the old CHECK rejecting every ``kis_mock`` row. The lookup requires
exactly one CHECK on this table that mentions ``venue`` and the venue marker
``'alpaca_paper'``; anything else aborts the migration.

The replacement is added ``NOT VALID`` (an ``ACCESS EXCLUSIVE`` scan on the
journal would block writes while it runs) and validated by the following
revision (``20261204_hk8411_venue_val``) in its own transaction.

Downgrade refuses while any row uses the new venue (the older CHECK would reject
it, and the row is the only record of that order).
"""

# expand-contract: contract-step 8411
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261204_hk8411_kis_mock_venue"
down_revision: str | Sequence[str] | None = "20261204_hk8354_toss_live_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "review.mock_strategy_orders"
CONSTRAINT = "paper_demo_venue"
_VENUES = (
    "alpaca_paper",
    "alpaca_paper_crypto",
    "binance_spot_demo",
    "binance_futures_demo",
)


def _drop_venue_check() -> None:
    """Drop the one venue CHECK, identified by column and value markers."""
    # expand-contract: contract-step 8411
    op.execute(
        """
        DO $hk8411$
        DECLARE
            names text[];
            cnt integer;
        BEGIN
            SELECT array_agg(conname), count(*) INTO names, cnt
              FROM pg_constraint
             WHERE conrelid = 'review.mock_strategy_orders'::regclass
               AND contype = 'c'
               AND pg_get_constraintdef(oid) LIKE '%venue%'
               AND pg_get_constraintdef(oid) LIKE '%alpaca_paper%';
            IF cnt <> 1 THEN
                RAISE EXCEPTION
                    'hk 8411: expected exactly one venue CHECK on %, found %',
                    'review.mock_strategy_orders', cnt;
            END IF;
            EXECUTE format(
                'ALTER TABLE review.mock_strategy_orders DROP CONSTRAINT %I',
                names[1]
            );
        END $hk8411$;
        """
    )


def _add_venue_check(venues: Sequence[str], *, not_valid: bool) -> None:
    values = ", ".join(f"'{venue}'" for venue in venues)
    # expand-contract: contract-step 8411
    op.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {CONSTRAINT} "
        f"CHECK (venue IN ({values}))" + (" NOT VALID" if not_valid else "")
    )


def upgrade() -> None:
    _drop_venue_check()
    _add_venue_check((*_VENUES, "kis_mock"), not_valid=True)


def downgrade() -> None:
    # expand-contract: contract-step 8411
    op.execute(
        """
        DO $hk8411$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM review.mock_strategy_orders WHERE venue = 'kis_mock'
            ) THEN
                RAISE EXCEPTION
                    'hk 8411: kis_mock journal rows exist; downgrade refused';
            END IF;
        END $hk8411$;
        """
    )
    _drop_venue_check()
    _add_venue_check(_VENUES, not_valid=False)

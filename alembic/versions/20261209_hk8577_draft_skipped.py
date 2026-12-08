"""Allow the ``skipped`` event on order drafts (hk 8577).

Revision ID: 20261209_hk8577_draft_skipped
Revises: 20261207_hk8543_order_drafts

Additive: the event kind CHECK gains one value. The tables stay append-only
(the hk 8543 triggers are untouched) and no object is created. Downgrade
refuses while a ``skipped`` event exists.
"""

# expand-contract: contract-step 8577

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261209_hk8577_draft_skipped"
down_revision: str | Sequence[str] | None = "20261207_hk8543_order_drafts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _swap_kind_check(kinds: str) -> None:
    # Found by definition: the stored name depends on the naming convention.
    # expand-contract: contract-step 8577
    op.execute(
        """
        DO $$
        DECLARE c record;
        BEGIN
            FOR c IN
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'review.order_draft_events'::regclass
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) LIKE '%superseded%'
            LOOP
                EXECUTE format(
                    'ALTER TABLE review.order_draft_events DROP CONSTRAINT %I',
                    c.conname
                );
            END LOOP;
        END $$;
        """
    )
    # expand-contract: contract-step 8577
    op.execute(
        "ALTER TABLE review.order_draft_events ADD CONSTRAINT "
        f"ck_order_draft_events_kind CHECK (kind IN ({kinds}))"
    )


def upgrade() -> None:
    _swap_kind_check("'withdrawn','superseded','skipped'")
    # Project rule 18: the app role keeps insert-only access, only if it exists.
    # expand-contract: contract-step 8577
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.order_draft_events TO at_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # expand-contract: contract-step 8577
    op.execute("LOCK TABLE review.order_draft_events IN ACCESS EXCLUSIVE MODE")
    # expand-contract: contract-step 8577
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT FROM review.order_draft_events WHERE kind = 'skipped'
            ) THEN
                RAISE EXCEPTION 'cannot downgrade with skipped order drafts';
            END IF;
        END
        $$;
    """)
    _swap_kind_check("'withdrawn','superseded'")

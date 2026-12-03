"""hk 7868: drop the stale scoring holdings CHECK left by hk 7850.

Revision ID: 20261201_hk7868_hold_drop
Revises: 20261201_hk7850_usdm_hold_val

Production ``pg_constraint`` on ``review.candidate_scoring_holdings`` holds
BOTH:

* ``ck_candidate_scoring_holdings_broker_market`` (new, validated) — admits
  ``binance-usdm x binance``;
* ``ck_candidate_scoring_holdings_ck_candidate_scoring_hold_95fa`` (old) —
  the hk 7786 vocabulary, which rejects ``binance-usdm`` rows.

Why the old one survived: hk 7786 created the table with ``op.create_table``
passing the full ``ck_...`` name as the ``CheckConstraint`` name. Production
upgrades run with ``target_metadata=Base.metadata`` in the migration context
(see ``alembic/env.py``), and ``SchemaObjects.metadata()`` copies that
metadata's ``ck`` naming convention (``ck_%(table_name)s_%(constraint_name)s``)
into the transient metadata behind ``op.create_table``. The convention
prefixed the already-prefixed name again and PostgreSQL truncated the
73-character result to 63 with a hash suffix. hk 7850's raw
``DROP CONSTRAINT IF EXISTS ck_candidate_scoring_holdings_broker_market``
therefore matched nothing (``IF EXISTS`` is silent) and the widened CHECK was
added alongside the stale one. Writes of ``binance-usdm x binance`` rows fail
on the stale CHECK.

So this revision drops by *definition*, not by name: every CHECK on the table
except the widened one whose ``pg_get_constraintdef`` text does not admit
``binance-usdm x binance`` goes. The widened constraint is kept by name AND
would survive the definition filter anyway (its text contains
``binance-usdm``).

Downgrade is a no-op: the stale on-disk name is a truncation artifact that
cannot be reconstructed reliably, and re-adding a CHECK that rejects
``binance-usdm`` would re-break the writer this revision unblocks. There is
nothing to restore.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261201_hk7868_hold_drop"
down_revision: str | Sequence[str] | None = "20261201_hk7850_usdm_hold_val"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop stale CHECKs by definition, keeping the widened vocabulary."""
    # expand-contract: contract-step 7868
    op.execute(
        """
        DO $$
        DECLARE
            r RECORD;
        BEGIN
            FOR r IN
                SELECT c.oid, c.conname
                  FROM pg_constraint c
                  JOIN pg_class t ON t.oid = c.conrelid
                  JOIN pg_namespace n ON n.oid = t.relnamespace
                 WHERE n.nspname = 'review'
                   AND t.relname = 'candidate_scoring_holdings'
                   AND c.contype = 'c'
            LOOP
                IF r.conname = 'ck_candidate_scoring_holdings_broker_market' THEN
                    CONTINUE;
                END IF;
                IF pg_get_constraintdef(r.oid) LIKE '%binance-usdm%' THEN
                    CONTINUE;
                END IF;
                EXECUTE 'ALTER TABLE review.candidate_scoring_holdings DROP CONSTRAINT '
                    || quote_ident(r.conname);
            END LOOP;
        END
        $$;
        """
    )


def downgrade() -> None:
    """No-op: the dropped CHECKs are stale by definition; nothing to restore."""
    pass

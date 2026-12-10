"""Drop the stored raw provider payload from intraday mover snapshots (hk 8655).

``public.invest_momentum_event_snapshots.raw_payload`` held the whole provider row
(about 575 MiB compressed) and no reader uses it. New rows are slimmed at the
writer (``slim_raw_payload``); this revision slims the existing rows. Only the
``trade_value_basis`` provenance key survives; any other content becomes NULL.

The update walks the id range in small batches, each its own transaction, so no
long lock is held and the run can be resumed. A rerun finds nothing to change.
Dead tuples are left for autovacuum; returning the space to the OS needs a
VACUUM FULL or pg_repack by an operator. No downgrade restores the payload.
"""

# expand-contract: contract-step 8655
import sqlalchemy as sa

from alembic import op

revision = "20261210_hk8655_momentum_raw_null"
down_revision = "20261209_hk8628_tech_rating"
branch_labels = None
depends_on = None

TABLE = "public.invest_momentum_event_snapshots"
BATCH_IDS = 20_000

#: Rows that still carry anything besides the provenance key.
_UPDATE = f"""
    UPDATE {TABLE}
       SET raw_payload = CASE
               WHEN jsonb_typeof(raw_payload) = 'object'
                AND coalesce(raw_payload ->> 'trade_value_basis', '') <> ''
               THEN jsonb_build_object(
                        'trade_value_basis', raw_payload -> 'trade_value_basis')
               ELSE NULL
           END
     WHERE id > :lo AND id <= :hi
       AND raw_payload IS NOT NULL
       AND CASE
               WHEN jsonb_typeof(raw_payload) = 'object'
               THEN (raw_payload - 'trade_value_basis') <> '{{}}'::jsonb
               ELSE true
           END
"""

_OFFLINE = _UPDATE.replace(":lo", "0").replace(":hi", "9223372036854775807")


def upgrade() -> None:
    migration = op.get_context()
    if migration.as_sql:
        op.execute(_OFFLINE)
        return
    with migration.autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            bind = op.get_bind()
            low, high = bind.execute(
                sa.text(f"SELECT min(id), max(id) FROM {TABLE}")
            ).one()
            if low is None:
                return
            start = low - 1
            while start < high:
                end = start + BATCH_IDS
                bind.execute(sa.text(_UPDATE), {"lo": start, "hi": end})
                start = end
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    """The dropped payload cannot be restored; nothing to undo."""

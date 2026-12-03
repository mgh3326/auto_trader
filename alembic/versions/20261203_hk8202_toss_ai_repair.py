"""hk 8202: remove the Toss AI loader rows written with the wrong payload shape.

Decision: ``decision/2026-12-03/at-toss-ai-repair`` (design session).

On 2026-12-03 03:42:28Z the loader ran with ``--commit`` for 2026-12-01..03
before it unwrapped ``body.result`` and read the integer ``signalDirection``.
238 rows were inserted into ``public.toss_ai_signals`` with ``base_date``,
``base_date_raw``, ``signal_direction`` and ``observed_at`` all NULL, all with
``ingested_at = 2026-12-03 03:42:28.751763+00``. The table is insert-only, so
the loader cannot re-insert those trace ids. The capture files stay on pi, so
the data is fully re-derivable and the loader reloads it correctly after this
revision.

Inside the revision's own transaction (one ``DO`` block, atomic) this:

* counts the rows matching exactly ``ingested_at = <that instant>`` AND
  ``signal_direction IS NULL`` AND ``base_date IS NULL`` and refuses (raises,
  nothing changes) when the count exceeds 238;
* disables only ``trg_toss_ai_signal_news_insert_only`` and
  ``trg_toss_ai_signals_insert_only`` (the ``no_truncate`` triggers stay on);
* deletes the matching news rows (FK child) and then the matching signal rows;
* re-enables both triggers.

Downgrade is a no-op: the deleted rows are re-derivable from the capture files.
"""

# expand-contract: contract-step 8202

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261203_hk8202_toss_ai_repair"
down_revision: str | Sequence[str] | None = "20261202_hk8063_reduce_intent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNALS = "toss_ai_signals"
NEWS = "toss_ai_signal_news"
BROKEN_INGESTED_AT = "2026-12-03 03:42:28.751763+00"
MAX_REPAIRED_ROWS = 238

PREDICATE = (
    f"ingested_at = '{BROKEN_INGESTED_AT}'::timestamptz "
    "AND signal_direction IS NULL AND base_date IS NULL"
)

REPAIR_SQL = f"""
DO $$
DECLARE
    n_signals bigint;
    n_deleted bigint;
BEGIN
    SELECT count(*) INTO n_signals FROM public.{SIGNALS} WHERE {PREDICATE};
    IF n_signals > {MAX_REPAIRED_ROWS} THEN
        RAISE EXCEPTION
            'refusing Toss AI repair: % rows match, expected at most {MAX_REPAIRED_ROWS}',
            n_signals;
    END IF;
    ALTER TABLE public.{NEWS} DISABLE TRIGGER trg_{NEWS}_insert_only;
    ALTER TABLE public.{SIGNALS} DISABLE TRIGGER trg_{SIGNALS}_insert_only;
    DELETE FROM public.{NEWS}
     WHERE trace_id IN (
         SELECT trace_id FROM public.{SIGNALS} WHERE {PREDICATE}
     );
    WITH deleted AS (
        DELETE FROM public.{SIGNALS} WHERE {PREDICATE} RETURNING 1
    )
    SELECT count(*) INTO n_deleted FROM deleted;
    IF n_deleted <> n_signals THEN
        RAISE EXCEPTION
            'Toss AI repair deleted % rows, expected %', n_deleted, n_signals;
    END IF;
    ALTER TABLE public.{SIGNALS} ENABLE TRIGGER trg_{SIGNALS}_insert_only;
    ALTER TABLE public.{NEWS} ENABLE TRIGGER trg_{NEWS}_insert_only;
END $$
"""


def upgrade() -> None:
    op.execute(REPAIR_SQL)


def downgrade() -> None:
    """No-op: the removed rows are re-derivable from the capture files."""

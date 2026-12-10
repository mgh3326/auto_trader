"""Delete the retired Benzinga NewsQuantified rows from the market-events tables (hk 8657).

Revision ID: 20261210_hk8657_news_rxn_purge
Revises: 20261210_hk8657_toss_1m_drop
Create Date: 2026-12-10

Decision ``decision/2026-12-10/at-retire-three-datasets``. Data only: no object is
created, altered or dropped, so no grant changes (hard rule 18).

The collector (``app/services/benzinga_news_quantified``, hk 7188) was removed in the
same change; its last write was on 2026-12-03. This migration deletes the rows it left,
all with ``category = 'news_reaction'``:

A. ``market_event_revisions`` rows. The table is append-only (row trigger
   ``trg_market_event_revisions_append_only``); per batch one ``DO`` block disables that
   row guard, deletes the batch and enables the guard again. Being one statement, a
   failure rolls the trigger state back with the delete, so the guard is never left off.
   The TRUNCATE guard is never touched.
B. ``market_event_values`` rows of those events.
C. ``market_events`` rows.
D. ``market_event_ingestion_partitions`` rows, so freshness and coverage stop reporting a
   collector that no longer exists.

Batches run in autocommit over id windows, so each holds its locks for one batch only
(``lock_timeout`` 5s). Other categories and sources are never selected.

Refuses (raises, nothing deleted) when a table, a column or the revision guard is not the
expected shape, when a ``news_reaction`` event, revision or ingestion partition (each
checked on its own: revisions and partitions have no foreign key to the events) has a
source other than ``benzinga`` or a market other than ``us``; every delete also carries
the ``benzinga``/``us`` predicates, or when ``market_event_sources`` (append-only, no cascade)
holds a row that points at one of these events. Re-running is safe: once nothing is left
it does nothing.

Disk space: deleted rows become dead tuples. The design session runs ``VACUUM (VERBOSE)``
on the four tables afterwards and ``VACUUM FULL`` (or ``pg_repack``) only if the files
must shrink (about 118 MiB of the rows); this migration does not take that lock.

Downgrade does nothing but log a warning: the deleted rows cannot be restored from the
database, and the chain tests walk every revision down on an empty database.
"""

# expand-contract: contract-step 8657
import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261210_hk8657_news_rxn_purge"
down_revision: str | Sequence[str] | None = "20261210_hk8657_toss_1m_drop"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATEGORY = "news_reaction"
_SOURCE = "benzinga"
_MARKET = "us"
_REVISION_GUARD = "trg_market_event_revisions_append_only"
_REVISION_TRUNCATE_GUARD = "trg_market_event_revisions_truncate"
_ID_WINDOW = 20_000

_EXPECTED_COLUMNS = {
    "market_events": {"id", "source", "category", "market"},
    "market_event_values": {"id", "event_id"},
    "market_event_revisions": {"id", "source", "category", "market"},
    "market_event_sources": {"id", "event_id"},
    "market_event_ingestion_partitions": {"id", "source", "category", "market"},
}


def _check_shape(conn: sa.Connection) -> None:
    for table, expected in _EXPECTED_COLUMNS.items():
        found = {
            row[0]
            for row in conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :table"
                ),
                {"table": table},
            )
        }
        if not expected <= found:
            raise RuntimeError(
                f"hk 8657 refuses: public.{table} is missing columns "
                f"{sorted(expected - found)}"
            )
    states = dict(
        conn.execute(
            sa.text(
                "SELECT tgname, tgenabled::text FROM pg_trigger "
                "WHERE tgrelid = 'public.market_event_revisions'::regclass "
                "AND NOT tgisinternal"
            )
        ).all()
    )
    for name in (_REVISION_GUARD, _REVISION_TRUNCATE_GUARD):
        if states.get(name) != "O":
            raise RuntimeError(
                f"hk 8657 refuses: trigger {name} is missing or not enabled "
                f"(found {states.get(name)!r})"
            )
    for table in (
        "market_events",
        "market_event_revisions",
        "market_event_ingestion_partitions",
    ):
        # Revisions and partitions carry source and market themselves and have no foreign
        # key to market_events, so each table is checked on its own.
        foreign = conn.execute(
            sa.text(
                f"SELECT count(*) FROM public.{table} WHERE category = :category "
                "AND (source IS DISTINCT FROM :source OR market IS DISTINCT FROM :market)"
            ),
            {"category": _CATEGORY, "source": _SOURCE, "market": _MARKET},
        ).scalar_one()
        if foreign:
            raise RuntimeError(
                f"hk 8657 refuses: {foreign} {_CATEGORY} rows in {table} have a source "
                f"or market other than {_SOURCE}/{_MARKET}"
            )
    pointed = conn.execute(
        sa.text(
            "SELECT count(*) FROM public.market_event_sources AS s "
            "JOIN public.market_events AS e ON e.id = s.event_id "
            "WHERE e.category = :category"
        ),
        {"category": _CATEGORY},
    ).scalar_one()
    if pointed:
        raise RuntimeError(
            f"hk 8657 refuses: {pointed} market_event_sources rows (append-only) point "
            f"at {_CATEGORY} events"
        )


def _id_windows(conn: sa.Connection, table: str) -> list[tuple[int, int]]:
    low, high = conn.execute(
        sa.text(
            f"SELECT min(id), max(id) FROM public.{table} WHERE category = :category "
            "AND source = :source AND market = :market"
        ),
        {"category": _CATEGORY, "source": _SOURCE, "market": _MARKET},
    ).one()
    if low is None:
        return []
    return [(start, start + _ID_WINDOW) for start in range(low, high + 1, _ID_WINDOW)]


def _delete_revisions(conn: sa.Connection) -> None:
    for low, high in _id_windows(conn, "market_event_revisions"):
        # Ids are integers read from the table; the window bounds are Python ints.
        conn.execute(
            sa.text(
                "DO $retention$ BEGIN "
                "ALTER TABLE public.market_event_revisions "
                f"DISABLE TRIGGER {_REVISION_GUARD}; "
                "DELETE FROM public.market_event_revisions "
                f"WHERE category = '{_CATEGORY}' AND source = '{_SOURCE}' "
                f"AND market = '{_MARKET}' "
                f"AND id >= {int(low)} AND id < {int(high)}; "
                "ALTER TABLE public.market_event_revisions "
                f"ENABLE TRIGGER {_REVISION_GUARD}; "
                "END $retention$"
            )
        )


def _delete_values_and_events(conn: sa.Connection) -> None:
    for low, high in _id_windows(conn, "market_events"):
        params = {
            "category": _CATEGORY,
            "source": _SOURCE,
            "market": _MARKET,
            "low": low,
            "high": high,
        }
        conn.execute(
            sa.text(
                "DELETE FROM public.market_event_values WHERE event_id IN ("
                "SELECT id FROM public.market_events WHERE category = :category "
                "AND source = :source AND market = :market "
                "AND id >= :low AND id < :high)"
            ),
            params,
        )
        conn.execute(
            sa.text(
                "DELETE FROM public.market_events WHERE category = :category "
                "AND source = :source AND market = :market "
                "AND id >= :low AND id < :high"
            ),
            params,
        )


def _delete_partitions(conn: sa.Connection) -> None:
    conn.execute(
        sa.text(
            "DELETE FROM public.market_event_ingestion_partitions "
            "WHERE category = :category AND source = :source AND market = :market"
        ),
        {"category": _CATEGORY, "source": _SOURCE, "market": _MARKET},
    )


def _verify(conn: sa.Connection) -> None:
    _check_shape(conn)  # the revision guards are enabled again
    for table in (
        "market_event_revisions",
        "market_events",
        "market_event_ingestion_partitions",
    ):
        left = conn.execute(
            sa.text(
                f"SELECT count(*) FROM public.{table} WHERE category = :category "
                "AND source = :source AND market = :market"
            ),
            {"category": _CATEGORY, "source": _SOURCE, "market": _MARKET},
        ).scalar_one()
        if left:
            raise RuntimeError(f"hk 8657: {left} {_CATEGORY} rows remain in {table}")


def _purge(conn: sa.Connection) -> None:
    _check_shape(conn)
    conn.execute(sa.text("SET lock_timeout = '5s'"))
    try:
        _delete_revisions(conn)
        _delete_values_and_events(conn)
        _delete_partitions(conn)
        _verify(conn)
    finally:
        conn.execute(sa.text("RESET lock_timeout"))


def upgrade() -> None:
    migration = op.get_context()
    if migration.as_sql:
        # A data migration whose batches depend on what the database holds.
        return
    with migration.autocommit_block():
        _purge(op.get_bind())


def downgrade() -> None:
    # Not a refusal: the chain tests (and any rehearsal) walk every revision down on an
    # empty database. Nothing is restored.
    logging.getLogger("alembic.runtime.migration").warning(
        "hk 8657 downgrade: the deleted news_reaction market_events, market_event_values, market_event_revisions and partition rows are not restored"
    )

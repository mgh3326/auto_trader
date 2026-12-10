"""Trim the KRX short-balance table to its newest 252 trade dates (hk 8657).

Revision ID: 20261210_hk8657_short_bal_trim
Revises: 20261210_hk8654_fnguide_trim
Create Date: 2026-12-10

Decision ``decision/2026-12-10/at-retire-three-datasets``. Data only: no object is
created, altered or dropped, so no grant changes (hard rule 18).

``public.kr_krx_short_balance_daily`` (hk 7347) is insert-only. This migration deletes
the rows of every trade date older than the 252nd newest distinct ``trade_date`` and
nothing else. For each batch of whole dates one ``DO`` block disables the row-level
guard ``trg_kr_krx_short_balance_daily_insert_only``, deletes those dates and enables the
guard again; being one statement, a failure rolls the trigger state back with the
delete, so the guard is never left off. The TRUNCATE guard is never touched. Batches run
in autocommit, so each holds its table lock for one batch only (``lock_timeout`` 5s).

Refuses (raises, nothing deleted) when the table, a column, the row guard or the
TRUNCATE guard is not the expected shape, and re-checks that the row guard is enabled at
the end. Re-running is safe: once the table holds 252 dates or fewer it does nothing.

The same rule keeps running through ``scripts/prune_krx_short_balance.py``.

Disk space: deleted rows become dead tuples. The design session runs
``VACUUM (VERBOSE) public.kr_krx_short_balance_daily`` afterwards and ``VACUUM FULL`` (or
``pg_repack``) only if the file must shrink (about 383 MiB of the 596 MiB table); this
migration does not take that lock.

Downgrade does nothing but log a warning: the deleted rows cannot be restored from the
database (the chain tests walk every revision down on an empty database). The operator
extract they came from lives outside git (``scripts/import_krx_short_balance.py``).
"""

# expand-contract: contract-step 8657
import logging
from collections.abc import Sequence
from datetime import date

import sqlalchemy as sa

from alembic import op

revision: str = "20261210_hk8657_short_bal_trim"
down_revision: str | Sequence[str] | None = "20261210_hk8654_fnguide_trim"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A literal copy of app/services/krx_short_balance/retention.py (a migration must not
# follow later edits to it); tests/services/test_hk8657_short_balance_trim_migration.py
# pins the two together.
_KEEP_SESSIONS = 252
_TABLE = "public.kr_krx_short_balance_daily"
_ROW_GUARD = "trg_kr_krx_short_balance_daily_insert_only"
_TRUNCATE_GUARD = "trg_kr_krx_short_balance_daily_no_truncate"
_BATCH_DATES = 20

_EXPECTED_COLUMNS = {
    "trade_date",
    "market",
    "symbol",
    "balance_quantity",
    "listed_shares",
    "balance_amount",
    "market_cap",
    "balance_ratio_pct",
    "available_at",
    "available_at_basis",
    "backfilled",
    "source",
    "source_sha256",
    "first_received_at",
}


def _check_shape(conn: sa.Connection) -> None:
    found = {
        row[0]
        for row in conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name = 'kr_krx_short_balance_daily'"
            )
        )
    }
    if not _EXPECTED_COLUMNS <= found:
        raise RuntimeError(
            "hk 8657 refuses: public.kr_krx_short_balance_daily is missing columns "
            f"{sorted(_EXPECTED_COLUMNS - found)}"
        )
    states = dict(
        conn.execute(
            sa.text(
                "SELECT tgname, tgenabled::text FROM pg_trigger "
                "WHERE tgrelid = 'public.kr_krx_short_balance_daily'::regclass "
                "AND NOT tgisinternal"
            )
        ).all()
    )
    for name in (_ROW_GUARD, _TRUNCATE_GUARD):
        if states.get(name) != "O":
            raise RuntimeError(
                f"hk 8657 refuses: trigger {name} is missing or not enabled "
                f"(found {states.get(name)!r})"
            )


def _old_dates(conn: sa.Connection) -> list[date]:
    cutoff = conn.execute(
        sa.text(
            f"SELECT trade_date FROM {_TABLE} GROUP BY trade_date "
            "ORDER BY trade_date DESC OFFSET :offset LIMIT 1"
        ),
        {"offset": _KEEP_SESSIONS - 1},
    ).scalar_one_or_none()
    if cutoff is None:
        return []
    return [
        row[0]
        for row in conn.execute(
            sa.text(
                f"SELECT DISTINCT trade_date FROM {_TABLE} "
                "WHERE trade_date < :cutoff ORDER BY trade_date"
            ),
            {"cutoff": cutoff},
        )
    ]


def _batch_sql(days: Sequence[date]) -> str:
    literal = ", ".join(f"DATE '{day.isoformat()}'" for day in days)
    return (
        "DO $retention$ BEGIN "
        f"ALTER TABLE {_TABLE} DISABLE TRIGGER {_ROW_GUARD}; "
        f"DELETE FROM {_TABLE} WHERE trade_date IN ({literal}); "
        f"ALTER TABLE {_TABLE} ENABLE TRIGGER {_ROW_GUARD}; "
        "END $retention$"
    )


def _trim(conn: sa.Connection) -> None:
    _check_shape(conn)
    days = _old_dates(conn)
    if not days:
        return
    conn.execute(sa.text("SET lock_timeout = '5s'"))
    try:
        for start in range(0, len(days), _BATCH_DATES):
            conn.execute(sa.text(_batch_sql(days[start : start + _BATCH_DATES])))
    finally:
        conn.execute(sa.text("RESET lock_timeout"))
    _check_shape(conn)  # both guards enabled again
    left = len(_old_dates(conn))
    if left:
        raise RuntimeError(f"hk 8657: {left} trade dates older than the window remain")


def upgrade() -> None:
    migration = op.get_context()
    if migration.as_sql:
        # A data migration whose batches depend on what the database holds.
        return
    with migration.autocommit_block():
        _trim(op.get_bind())


def downgrade() -> None:
    # Not a refusal: the chain tests (and any rehearsal) walk every revision down on an
    # empty database. Nothing is restored.
    logging.getLogger("alembic.runtime.migration").warning(
        "hk 8657 downgrade: the deleted kr_krx_short_balance_daily rows are not restored; re-import the operator extract (scripts/import_krx_short_balance.py) if they are needed"
    )

"""Drop the retired Toss combined KRX/NXT 1-minute research table (hk 8657).

Revision ID: 20261210_hk8657_toss_1m_drop
Revises: 20261210_hk8657_short_bal_trim
Create Date: 2026-12-10

Decision ``decision/2026-12-10/at-retire-three-datasets``. Drops
``research.kr_candles_1m_toss`` (migration ``20260804_toss_phase2``) and its four
continuous aggregates ``research.kr_candles_{5m,15m,30m,1h}_toss`` where TimescaleDB
created them. The collector, the backfill CLI and the staging loader that wrote the table
were removed in the same change; its writes stopped on 2026-09-30.

Dropping the table also removes its grants and any job registered on the hypertable; no
refresh policy was ever installed (``20260804_toss_phase2``).

Refuses (raises, nothing dropped) when the table is not the expected shape or when any
row was retrieved at or after ``2026-10-01 00:00 UTC``: the table is meant to be dead, so
a newer row means a writer is still alive. A database where the table is already gone is
left as it is. ``DROP`` without ``CASCADE`` also refuses when anything unexpected depends
on the table.

BEFORE APPLYING: the design session must back the table up to ``/srv/at/dumps``. The table
is a TimescaleDB hypertable: ``pg_dump -t research.kr_candles_1m_toss`` selects only the
empty parent and omits the chunks that hold the rows, so it is NOT a backup. Take a schema
dump (``pg_dump -s -t research.kr_candles_1m_toss``) plus a row export
(``\\copy (SELECT * FROM research.kr_candles_1m_toss) TO
'/srv/at/dumps/kr_candles_1m_toss.csv' CSV``), and check that the export has as many rows
as ``SELECT count(*) FROM research.kr_candles_1m_toss`` (1,171,860 on 2026-12-10). To
restore, recreate the table from the schema dump, ``create_hypertable`` it, and ``\\copy``
the rows back (or use a TimescaleDB-aware database backup instead). This migration cannot
restore anything.

Disk space: the drop returns the table's files (about 315 MiB) to the filesystem at
commit; no ``VACUUM FULL`` is needed for it.

Downgrade does nothing but log a warning: the rows are gone and the older
``20260804_toss_phase2`` downgrade tolerates the absent table. Restore the table from the
dump if it is needed.
"""

# expand-contract: contract-step 8657
import logging
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa

from alembic import op

revision: str = "20261210_hk8657_toss_1m_drop"
down_revision: str | Sequence[str] | None = "20261210_hk8657_short_bal_trim"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "kr_candles_1m_toss"
_CAGGS = (
    "kr_candles_5m_toss",
    "kr_candles_15m_toss",
    "kr_candles_30m_toss",
    "kr_candles_1h_toss",
)
_LAST_WRITE_BEFORE = "2026-10-01 00:00:00+00"
_EXPECTED_COLUMNS = {
    "time_utc",
    "session_date_kst",
    "symbol",
    "session_segment",
    "source",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "value",
    "value_semantics",
    "is_padding",
    "pre_nxt",
    "retrieved_at",
    "batch_id",
}


def _table_exists(conn: sa.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text("SELECT to_regclass(:name) IS NOT NULL"),
            {"name": f"research.{_TABLE}"},
        ).scalar_one()
    )


def _check_shape(conn: sa.Connection) -> None:
    found = {
        row[0]
        for row in conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'research' AND table_name = :table"
            ),
            {"table": _TABLE},
        )
    }
    if not _EXPECTED_COLUMNS <= found:
        raise RuntimeError(
            f"hk 8657 refuses: research.{_TABLE} is missing columns "
            f"{sorted(_EXPECTED_COLUMNS - found)}"
        )
    newer = conn.execute(
        sa.text(
            f"SELECT count(*) FROM research.{_TABLE} WHERE retrieved_at >= :cutoff"
        ),
        {"cutoff": datetime.fromisoformat(_LAST_WRITE_BEFORE)},
    ).scalar_one()
    if newer:
        raise RuntimeError(
            f"hk 8657 refuses: {newer} rows in research.{_TABLE} were retrieved at or "
            f"after {_LAST_WRITE_BEFORE}; a writer is still alive"
        )


def upgrade() -> None:
    conn = op.get_bind()
    if op.get_context().as_sql:
        return
    if not _table_exists(conn):
        return
    _check_shape(conn)
    conn.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    # TimescaleDB requires the MATERIALIZED VIEW command for a continuous aggregate; on
    # plain PostgreSQL (CI) the views were never created and this is a no-op.
    for view in _CAGGS:
        # expand-contract: contract-step 8657
        op.execute(f"DROP MATERIALIZED VIEW IF EXISTS research.{view}")
    # expand-contract: contract-step 8657
    op.execute(f"DROP TABLE research.{_TABLE}")


def downgrade() -> None:
    # Not a refusal: the chain tests (and any rehearsal) walk every revision down on an
    # empty database, where the older ``20260804_toss_phase2`` downgrade drops with IF
    # EXISTS. The table is NOT recreated here.
    logging.getLogger("alembic.runtime.migration").warning(
        "hk 8657 downgrade: research.%s and its rows are not restored; recreate it "
        "from the schema dump, make it a hypertable and \\copy the rows back from the "
        "export taken before the upgrade (a plain pg_dump -t omits the chunk rows)",
        _TABLE,
    )

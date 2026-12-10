"""252-session retention for ``kr_krx_short_balance_daily`` (hk 8657).

The table is insert-only: BEFORE UPDATE/DELETE row triggers and a BEFORE TRUNCATE
trigger reject every change for every role. Retention is the one deliberate exception
and it is narrow: for a batch of whole trade dates older than the newest
``KEEP_SESSIONS`` distinct ``trade_date`` values, one ``DO`` block disables the
row-level guard, deletes those dates and enables the guard again. The ``DO`` block is a
single statement, so a failing delete rolls the trigger state back with it; the guard is
never left disabled. The TRUNCATE trigger is never touched.

Needs a role that owns the table (``ALTER TABLE ... DISABLE TRIGGER``). ``at_app`` only
has SELECT and INSERT, so the CLI must be pointed at an owner DSN.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

KEEP_SESSIONS = 252
TABLE = "public.kr_krx_short_balance_daily"
ROW_GUARD_TRIGGER = "trg_kr_krx_short_balance_daily_insert_only"
DEFAULT_BATCH_DATES = 20
LOCK_TIMEOUT = "5s"

# The oldest date still kept: the KEEP_SESSIONS-th newest distinct trade date. NULL when
# the table holds fewer distinct dates, in which case nothing is selected.
_CUTOFF_SQL = (
    "SELECT trade_date FROM public.kr_krx_short_balance_daily "
    "GROUP BY trade_date ORDER BY trade_date DESC OFFSET :offset LIMIT 1"
)
_SELECTED_DATES_SQL = (
    "SELECT trade_date, count(*) FROM public.kr_krx_short_balance_daily "
    "WHERE trade_date < :cutoff GROUP BY trade_date ORDER BY trade_date"
)


@dataclass(frozen=True)
class RetentionPlan:
    keep_sessions: int
    cutoff: date | None
    # (trade_date, rows) for every date older than the cutoff, oldest first.
    selected: tuple[tuple[date, int], ...]

    @property
    def rows(self) -> int:
        return sum(count for _day, count in self.selected)

    @property
    def dates(self) -> int:
        return len(self.selected)


async def plan(
    conn: AsyncConnection, *, keep_sessions: int = KEEP_SESSIONS
) -> RetentionPlan:
    """Read-only: which whole trade dates are older than the kept window."""
    if keep_sessions < 1:
        raise ValueError("keep_sessions must be >= 1")
    cutoff = (
        await conn.execute(sa.text(_CUTOFF_SQL), {"offset": keep_sessions - 1})
    ).scalar_one_or_none()
    if cutoff is None:
        return RetentionPlan(keep_sessions, None, ())
    rows = (await conn.execute(sa.text(_SELECTED_DATES_SQL), {"cutoff": cutoff})).all()
    return RetentionPlan(
        keep_sessions, cutoff, tuple((day, int(count)) for day, count in rows)
    )


def delete_batch_sql(days: Sequence[date]) -> str:
    """One DO block: guard off, delete whole dates, guard on. Dates come from the table."""
    if not days:
        raise ValueError("a batch needs at least one trade date")
    literal = ", ".join(f"DATE '{day.isoformat()}'" for day in days)
    return (
        "DO $retention$ BEGIN "
        f"ALTER TABLE {TABLE} DISABLE TRIGGER {ROW_GUARD_TRIGGER}; "
        f"DELETE FROM {TABLE} WHERE trade_date IN ({literal}); "
        f"ALTER TABLE {TABLE} ENABLE TRIGGER {ROW_GUARD_TRIGGER}; "
        "END $retention$"
    )


async def guard_is_enabled(conn: AsyncConnection) -> bool:
    state = (
        await conn.execute(
            sa.text(
                "SELECT tgenabled::text FROM pg_trigger "
                "WHERE tgrelid = 'public.kr_krx_short_balance_daily'::regclass "
                "AND tgname = :name AND NOT tgisinternal"
            ),
            {"name": ROW_GUARD_TRIGGER},
        )
    ).scalar_one_or_none()
    return state == "O"


async def prune(
    conn: AsyncConnection,
    chosen: RetentionPlan,
    *,
    batch_dates: int = DEFAULT_BATCH_DATES,
) -> int:
    """Delete the planned dates in autocommit batches. ``conn`` must be AUTOCOMMIT.

    Refuses when the row guard is missing or already disabled (unexpected shape), and
    checks again afterwards. Returns the number of dates removed.
    """
    if batch_dates < 1:
        raise ValueError("batch_dates must be >= 1")
    if not chosen.selected:
        return 0
    if not await guard_is_enabled(conn):
        raise RuntimeError(
            f"refusing: {ROW_GUARD_TRIGGER} is missing or not enabled on {TABLE}"
        )
    days = [day for day, _count in chosen.selected]
    await conn.execute(sa.text(f"SET lock_timeout = '{LOCK_TIMEOUT}'"))
    try:
        for start in range(0, len(days), batch_dates):
            await conn.execute(
                sa.text(delete_batch_sql(days[start : start + batch_dates]))
            )
    finally:
        await conn.execute(sa.text("RESET lock_timeout"))
    if not await guard_is_enabled(conn):
        raise RuntimeError(f"{ROW_GUARD_TRIGGER} is not enabled after retention")
    return len(days)

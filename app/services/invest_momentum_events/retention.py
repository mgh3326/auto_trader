"""Retention of old US mover snapshot rows (hk 8655).

A US trading day stores every 5-minute run of every source, ~140k rows a day, but
the readers of an older day only look at a few facts per ``(symbol, session,
side)`` group:

* ``first_captures`` / ``retro_timeline`` / ``session_observation``: the first row
  of a symbol by ``snapshot_at, rank, trade_type, market_type`` and the lowest rank;
* ``us_mover_causes``: the first row by ``first_received_at, rank`` (its values),
  the lowest rank and the distinct sources.

For a US ``trading_date`` older than the keep window this keeps, per
``(symbol, session, side)``, every row that is first or tied-first under one of
those four orderings and deletes the rest. The kept set is a superset of "the first
capture", so those readers return the same output as before. KR rows are never
touched. Rerunning deletes nothing: a kept row is still first in what is left.

Not preserved: a read pinned to a time *inside* an old day (``as_of`` before its
end) or the per-run time series of ``us_premarket_forward`` for that day.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TABLE = "public.invest_momentum_event_snapshots"
MARKET = "us"
#: Candidate scoring reads the last seven days of rows; nothing newer is touched.
MIN_KEEP_DAYS = 7

_GROUP = "symbol, split_part(surface, ':', 3), order_type"


def _ranked(table: str) -> str:
    return f"""
        SELECT id,
               rank() OVER (PARTITION BY {_GROUP}
                            ORDER BY snapshot_at, rank, trade_type NULLS LAST,
                                     market_type NULLS LAST) AS by_snapshot,
               rank() OVER (PARTITION BY {_GROUP}
                            ORDER BY first_received_at NULLS LAST, rank) AS by_receipt,
               rank() OVER (PARTITION BY {_GROUP} ORDER BY rank) AS by_rank,
               rank() OVER (PARTITION BY {_GROUP}, source
                            ORDER BY first_received_at NULLS LAST, rank) AS by_source
          FROM {table}
         WHERE market = '{MARKET}' AND trading_date = :day
    """


def deletable_ids_sql(table: str = TABLE) -> str:
    """Ids of one day's rows no covered reader needs."""
    return f"""
        SELECT id FROM ({_ranked(table)}) AS ranked
         WHERE by_snapshot > 1 AND by_receipt > 1 AND by_rank > 1 AND by_source > 1
    """


def delete_day_sql(table: str = TABLE) -> str:
    return f"""
        DELETE FROM {table}
         WHERE market = '{MARKET}' AND trading_date = :day
           AND id IN ({deletable_ids_sql(table)})
    """


def count_day_sql(table: str = TABLE) -> str:
    return f"""
        SELECT (SELECT count(*) FROM {table}
                 WHERE market = '{MARKET}' AND trading_date = :day) AS total,
               (SELECT count(*) FROM ({deletable_ids_sql(table)}) AS d) AS deletable
    """


def days_sql(table: str = TABLE) -> str:
    return f"""
        SELECT DISTINCT trading_date FROM {table}
         WHERE market = '{MARKET}' AND trading_date < :cutoff
         ORDER BY trading_date
    """


def retention_cutoff(today: dt.date, keep_days: int) -> dt.date:
    """First trading date that is kept; earlier US days are thinned."""
    if keep_days < MIN_KEEP_DAYS:
        raise ValueError(f"keep_days must be at least {MIN_KEEP_DAYS}")
    return today - dt.timedelta(days=keep_days)


SessionFactory = Callable[[], Any]


async def run_retention(
    session_factory: SessionFactory,
    *,
    cutoff: dt.date,
    commit: bool,
    table: str = TABLE,
) -> dict[str, Any]:
    """Preview (default) or delete the thinned rows, one trading day per transaction."""
    days: list[dict[str, Any]] = []
    async with session_factory() as session:
        found = (await session.execute(text(days_sql(table)), {"cutoff": cutoff})).all()
    for (day,) in found:
        async with session_factory() as session:
            entry = await _thin_day(session, day, commit=commit, table=table)
        days.append(entry)
    return {
        "mode": "commit" if commit else "preview",
        "market": MARKET,
        "keep_from": cutoff.isoformat(),
        "days": days,
        "rows_total": sum(d["total"] for d in days),
        "rows_deleted" if commit else "rows_deletable": sum(
            d["deleted" if commit else "deletable"] for d in days
        ),
    }


async def _thin_day(
    session: AsyncSession, day: dt.date, *, commit: bool, table: str
) -> dict[str, Any]:
    counts = (await session.execute(text(count_day_sql(table)), {"day": day})).one()
    entry: dict[str, Any] = {
        "trading_date": str(day),
        "total": int(counts.total),
        "deletable": int(counts.deletable),
    }
    if commit:
        result = await session.execute(text(delete_day_sql(table)), {"day": day})
        deleted = int(getattr(result, "rowcount", 0) or 0)
        if deleted != entry["deletable"]:
            await session.rollback()
            raise RuntimeError(
                f"{day}: counted {entry['deletable']} rows but deleted {deleted}"
            )
        await session.commit()
        entry["deleted"] = deleted
    return entry

"""The sole writer for hk 7246 append-only research tables."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

INSERT_BAR_SQL = """
INSERT INTO research.upbit_squeeze_shadow_bars (
    market, exploratory, bar_open_at, bar_close_at, first_received_at,
    state, unknown_reason, bb_lower, bb_upper, kc_lower, kc_upper,
    is_release, prior_realized_variance, sample_eligible
) VALUES (
    :market, :exploratory, :bar_open_at, :bar_close_at, :first_received_at,
    :state, :unknown_reason, :bb_lower, :bb_upper, :kc_lower, :kc_upper,
    :is_release, :prior_realized_variance, :sample_eligible
)
ON CONFLICT (market, bar_open_at) DO NOTHING
RETURNING id
"""

INSERT_OUTCOME_SQL = """
INSERT INTO research.upbit_squeeze_shadow_outcomes (
    market, bar_open_at, computed_at, realized_variance, missing_reason
) VALUES (
    :market, :bar_open_at, :computed_at, :realized_variance, :missing_reason
)
ON CONFLICT (market, bar_open_at) DO NOTHING
RETURNING id
"""

INSERT_SOURCE_CHECK_SQL = """
INSERT INTO research.upbit_squeeze_shadow_source_checks (
    market, minute_at, checked_at, source_minute_present, stored_minute_present, reason
) VALUES (
    :market, :minute_at, :checked_at, :source_minute_present, :stored_minute_present, :reason
)
RETURNING id
"""


async def insert_bars(
    session: AsyncSession,
    rows: Sequence[dict[str, object]],
) -> int:
    inserted = 0
    statement = text(INSERT_BAR_SQL)
    for row in rows:
        inserted += (
            await session.execute(statement, row)
        ).scalar_one_or_none() is not None
    return inserted


async def insert_outcome(
    session: AsyncSession,
    *,
    market: str,
    bar_open_at,
    computed_at,
    realized_variance: str | None,
    missing_reason: str | None,
) -> bool:
    result = await session.execute(
        text(INSERT_OUTCOME_SQL),
        {
            "market": market,
            "bar_open_at": bar_open_at,
            "computed_at": computed_at,
            "realized_variance": realized_variance,
            "missing_reason": missing_reason,
        },
    )
    return result.scalar_one_or_none() is not None


async def insert_source_check(
    session: AsyncSession,
    *,
    market: str,
    minute_at,
    checked_at,
    source_minute_present: bool,
    stored_minute_present: bool,
    reason: str | None,
) -> int:
    """Append independent later source evidence; never mutates the first verdict."""
    result = await session.execute(
        text(INSERT_SOURCE_CHECK_SQL),
        {
            "market": market,
            "minute_at": minute_at,
            "checked_at": checked_at,
            "source_minute_present": source_minute_present,
            "stored_minute_present": stored_minute_present,
            "reason": reason,
        },
    )
    return result.scalar_one()


async def pending_events(
    session: AsyncSession, *, settled_before, markets: Sequence[str]
):
    result = await session.execute(
        text(
            """
            SELECT b.market, b.bar_open_at, b.bar_close_at, b.is_release
            FROM research.upbit_squeeze_shadow_bars AS b
            LEFT JOIN research.upbit_squeeze_shadow_outcomes AS o
              ON o.market = b.market AND o.bar_open_at = b.bar_open_at
            WHERE b.state IN ('ON', 'OFF') AND b.sample_eligible
              AND o.id IS NULL
              AND b.market = ANY(:markets)
              AND b.bar_close_at + interval '60 minutes' <= :settled_before
            ORDER BY b.market, b.bar_open_at
            """
        ),
        {"settled_before": settled_before, "markets": list(markets)},
    )
    return list(result)

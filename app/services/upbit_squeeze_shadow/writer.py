"""The sole writer for Upbit squeeze append-only research tables."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

INSERT_BAR_SQL = """
WITH stamp AS MATERIALIZED (SELECT clock_timestamp() AS received_at)
INSERT INTO research.upbit_squeeze_shadow_bars (
    market, exploratory, bar_open_at, bar_close_at, first_received_at,
    state, unknown_reason, bb_lower, bb_upper, kc_lower, kc_upper,
    is_release, prior_realized_variance, sample_eligible, timing_version
)
SELECT :market, :exploratory, :bar_open_at, :bar_close_at, received_at,
       :state, :unknown_reason, :bb_lower, :bb_upper, :kc_lower, :kc_upper,
       FALSE, :prior_realized_variance, FALSE, 2
FROM stamp
WHERE received_at >= :bar_close_at AND received_at < :window_end
ON CONFLICT (market, bar_open_at) DO NOTHING
RETURNING bar_open_at, state, sample_eligible
"""

INSERT_OUTCOME_SQL = """
INSERT INTO research.upbit_squeeze_shadow_outcomes (
    market, bar_open_at, computed_at, realized_variance, missing_reason
)
SELECT market, bar_open_at, clock_timestamp(), :realized_variance, :missing_reason
FROM research.upbit_squeeze_shadow_admissions
WHERE market = :market AND bar_open_at = :bar_open_at
  AND label_start_at + interval '60 minutes' <= clock_timestamp()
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


async def insert_bar(session: AsyncSession, row: dict[str, object]):
    inserted = (await session.execute(text(INSERT_BAR_SQL), row)).first()
    if inserted is not None:
        return inserted, True
    winner = await session.execute(
        text("""
            SELECT bar_open_at, state, sample_eligible AND timing_version = 2 AS sample_eligible
            FROM research.upbit_squeeze_shadow_bars
            WHERE market = :market AND bar_open_at = :bar_open_at
        """),
        {"market": row["market"], "bar_open_at": row["bar_open_at"]},
    )
    return winner.first(), False


async def admit_committed(session: AsyncSession, *, markets: Sequence[str]) -> None:
    await session.execute(
        text("SELECT research.admit_upbit_squeeze(CAST(:markets AS text[]))"),
        {"markets": list(markets)},
    )


async def insert_outcome(
    session: AsyncSession,
    *,
    market: str,
    bar_open_at,
    realized_variance: Decimal | None,
    missing_reason: str | None,
) -> bool:
    result = await session.execute(
        text(INSERT_OUTCOME_SQL),
        {
            "market": market,
            "bar_open_at": bar_open_at,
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
            SELECT b.market, b.bar_open_at, b.label_start_at
            FROM research.upbit_squeeze_shadow_admissions AS b
            LEFT JOIN research.upbit_squeeze_shadow_outcomes AS o
              ON o.market = b.market AND o.bar_open_at = b.bar_open_at
            WHERE o.id IS NULL
              AND b.market = ANY(:markets)
              AND b.label_start_at + interval '60 minutes' <= :settled_before
            ORDER BY b.market, b.bar_open_at
            """
        ),
        {"settled_before": settled_before, "markets": list(markets)},
    )
    return list(result)

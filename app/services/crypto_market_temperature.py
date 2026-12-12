"""Append-only Upbit KRW market temperature from settled UTC daily candles."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_market_temperature import (
    COMPONENTS,
    Bar,
    _evaluate,
    composite,
)

DEFINITION_VERSION = "crypto-market-temperature/v1"
STABLECOIN_EXCLUSIONS = frozenset({"USDT", "USDC", "USD1", "USDE", "USDS"})
_INPUTS = text("""
    WITH eligible AS (
        SELECT u.market AS symbol, i.id AS instrument_id,
               COALESCE(i.base_asset, u.base_currency) AS base_asset
        FROM public.upbit_symbol_universe AS u
        LEFT JOIN public.crypto_instruments AS i
          ON i.venue_symbol = u.market AND i.venue = 'upbit'
         AND i.product = 'spot' AND i.quote_asset = 'KRW' AND i.status = 'active'
        WHERE u.quote_currency = 'KRW' AND u.is_active
    ), coverage AS (
        SELECT count(*) FILTER (
                   WHERE base_asset <> ALL(CAST(:stable_bases AS text[]))
               ) AS eligible_count,
               count(*) FILTER (
                   WHERE base_asset <> ALL(CAST(:stable_bases AS text[]))
                     AND EXISTS (
                         SELECT 1 FROM public.crypto_candles_1d AS settled
                         WHERE settled.instrument_id = eligible.instrument_id
                           AND settled.time >= :day_start AND settled.time < :day_end
                           AND settled.is_closed
                     )
               ) AS target_covered_count
        FROM eligible
    )
    SELECT e.symbol, (c.time AT TIME ZONE 'UTC')::date AS session_date,
           c.close, c.high, c.ingested_at,
           statement_timestamp() AS input_basis_at,
           coverage.eligible_count, coverage.target_covered_count
    FROM eligible AS e CROSS JOIN coverage
    LEFT JOIN public.crypto_candles_1d AS c
      ON c.instrument_id = e.instrument_id AND c.is_closed
     AND c.time >= :start AND c.time < :end
    ORDER BY e.symbol, c.time
""")


def calculate_temperature(universe: dict[str, dict[date, Bar]], sessions: list[date]):
    included = {
        symbol: bars
        for symbol, bars in universe.items()
        if symbol.removeprefix("KRW-") not in STABLECOIN_EXCLUSIONS
    }
    values: dict[str, float | None] = {}
    counts: dict[str, dict[str, Any]] = {}
    high_sessions = [
        day for day in sessions if day > sessions[-1] - timedelta(weeks=52)
    ]
    for component in COMPONENTS:
        excluded: dict[str, int] = {}
        checked = numerator = 0
        for bars in included.values():
            score = _evaluate(component, bars, sessions, high_sessions)
            if isinstance(score, str):
                excluded[score] = excluded.get(score, 0) + 1
            else:
                checked += 1
                numerator += score
        values[component] = numerator * 100 / checked if checked else None
        counts[component] = {
            "checked": checked,
            "excluded": excluded,
            "stablecoin_excluded": len(universe) - len(included),
        }
    return values, counts


async def build_snapshot(db: AsyncSession, day: date) -> dict[str, Any] | None:
    today_utc = datetime.now(UTC).date()
    if day >= today_utc:
        return None
    start = day - timedelta(days=400)
    result = await db.execute(
        _INPUTS,
        {
            "start": datetime.combine(start, datetime.min.time(), UTC),
            "end": datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC),
            "day_start": datetime.combine(day, datetime.min.time(), UTC),
            "day_end": datetime.combine(
                day + timedelta(days=1), datetime.min.time(), UTC
            ),
            "stable_bases": sorted(STABLECOIN_EXCLUSIONS),
        },
    )
    universe: dict[str, dict[date, Bar]] = {}
    input_basis_at = None
    eligible_count = target_covered_count = 0
    for row in result:
        input_basis_at = row.input_basis_at
        eligible_count = row.eligible_count
        target_covered_count = row.target_covered_count
        symbol = row.symbol
        bars = universe.setdefault(symbol, {})
        if row.session_date is not None:
            bars[row.session_date] = Bar(
                Decimal(row.close), Decimal(row.high), row.session_date < today_utc
            )
    if eligible_count <= 0 or target_covered_count != eligible_count or not universe:
        return None
    sessions = [start + timedelta(days=i) for i in range((day - start).days + 1)]
    if not universe:
        return None
    values, counts = calculate_temperature(universe, sessions)
    return {
        "session_date": day,
        **values,
        "counts": counts,
        "collection_coverage": {
            "status": "complete",
            "eligible_markets": eligible_count,
            "target_covered_markets": target_covered_count,
        },
        "composite": composite(values),
        "composite_basis": "inferred_equal_weight",
        "definition_version": DEFINITION_VERSION,
        "computed_at": datetime.now(UTC),
        "input_basis_at": input_basis_at or datetime.now(UTC),
    }


async def insert_snapshot(db: AsyncSession, snapshot: dict[str, Any]) -> bool:
    result = await db.execute(
        text("""
        INSERT INTO public.crypto_market_temperature
        (session_date, definition_version, long_trend, short_trend, rising_share,
         near_high, overheat_minus_oversold, counts, collection_coverage, composite,
         composite_basis, computed_at, input_basis_at)
        VALUES (:session_date, :definition_version, :long_trend, :short_trend,
         :rising_share, :near_high, :overheat_minus_oversold, CAST(:counts AS jsonb),
         CAST(:collection_coverage AS jsonb), :composite, :composite_basis,
         :computed_at, :input_basis_at)
        ON CONFLICT (session_date, definition_version) DO NOTHING RETURNING session_date
    """),
        {
            **snapshot,
            "counts": json.dumps(snapshot["counts"]),
            "collection_coverage": json.dumps(snapshot["collection_coverage"]),
        },
    )
    return result.scalar_one_or_none() is not None


async def read_snapshots(
    db: AsyncSession, start: date, end: date
) -> list[dict[str, Any]]:
    result = await db.execute(
        text("""
        SELECT session_date, definition_version, long_trend, short_trend,
               rising_share, near_high, overheat_minus_oversold, counts,
               collection_coverage, composite,
               composite_basis, computed_at, input_basis_at
        FROM public.crypto_market_temperature
        WHERE session_date BETWEEN :start AND :end ORDER BY session_date
    """),
        {"start": start, "end": end},
    )
    return [dict(row) for row in result.mappings()]


async def read_snapshot(db: AsyncSession, day: date) -> dict[str, Any] | None:
    result = await db.execute(
        text("""
        SELECT session_date, definition_version, long_trend, short_trend,
               rising_share, near_high, overheat_minus_oversold, counts,
               collection_coverage, composite, composite_basis, computed_at,
               input_basis_at
        FROM public.crypto_market_temperature
        WHERE session_date = :session_date AND definition_version = :definition_version
    """),
        {"session_date": day, "definition_version": DEFINITION_VERSION},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None

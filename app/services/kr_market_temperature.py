"""Compute and persist one versioned snapshot of settled KR market breadth."""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

import pandas as pd
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.daily_candles.kr_daily_bars import kr_daily_bar_kst_date
from app.services.daily_indicators import read_optional_daily_indicators
from app.services.market_events.session_calendar import trading_sessions_in_range
from app.services.technical_math import (
    DEFAULT_RSI_PERIOD,
    calculate_rsi_series,
    matching_indicator,
)

logger = logging.getLogger(__name__)

DEFINITION_VERSION = "kr-market-temperature/v1"
COMPOSITE_BASIS = "inferred_equal_weight"
RSI_HISTORY = 250
COMPONENTS = (
    "long_trend",
    "short_trend",
    "rising_share",
    "near_high",
    "overheat_minus_oversold",
)
Exclusion = Literal[
    "missing_session_bar",
    "unsettled_bar",
    "insufficient_history",
    "missing_history_bar",
    "invalid_price",
    "undefined_rsi",
]


@dataclass(frozen=True)
class Bar:
    close: Decimal
    high: Decimal
    settled: bool


def _valid(price: Decimal) -> bool:
    return price.is_finite() and price > 0


def _window(
    series: dict[date, Bar], dates: list[date], required: int
) -> list[Bar] | Exclusion:
    if len(dates) < required or min(series) > dates[-required]:
        return "insufficient_history"
    bars = []
    for day in dates:
        bar = series.get(day)
        if bar is None:
            return "missing_history_bar"
        if not bar.settled:
            return "unsettled_bar"
        bars.append(bar)
    return bars


def _evaluate(
    component: str,
    series: dict[date, Bar],
    sessions: list[date],
    high_sessions: list[date],
    indicator: Mapping[str, Any] | None = None,
) -> int | Exclusion:
    current = series.get(sessions[-1])
    if current is None:
        return "missing_session_bar"
    if not current.settled:
        return "unsettled_bar"
    if component == "near_high":
        bars = _window(series, high_sessions, len(high_sessions))
        if isinstance(bars, str):
            return bars
        if not _valid(current.close) or any(not _valid(bar.high) for bar in bars):
            return "invalid_price"
        return int(current.close >= Decimal("0.95") * max(bar.high for bar in bars))

    if component == "overheat_minus_oversold":
        minimum = DEFAULT_RSI_PERIOD + 1
        # Seed Wilder smoothing with up to 250 consecutive known sessions.
        dates = sessions[-minimum:]
        for day in reversed(sessions[-RSI_HISTORY:-minimum]):
            bar = series.get(day)
            if bar is None or not bar.settled or not _valid(bar.close):
                break
            dates.insert(0, day)
    else:
        minimum = {"long_trend": 200, "short_trend": 20, "rising_share": 2}[component]
        dates = sessions[-minimum:]
    bars = _window(series, dates, minimum)
    if isinstance(bars, str):
        return bars
    closes = [bar.close for bar in bars]
    if any(not _valid(close) for close in closes):
        return "invalid_price"
    if component == "overheat_minus_oversold":
        prices = pd.Series([float(close) for close in closes])
        rsi = matching_indicator(indicator, "rsi", prices.to_frame("close"), ("close",))
        if rsi is None:
            logger.debug(
                "daily_indicators fallback consumer=kr_market_temperature field=rsi14"
            )
            rsi = calculate_rsi_series(prices).iloc[-1]
        if pd.isna(rsi):
            # The shared calculation leaves zero Wilder loss undefined.
            if prices.is_monotonic_increasing and prices.iloc[-1] > prices.iloc[0]:
                return 1
            return "undefined_rsi"
        return int(rsi >= 70) - int(rsi <= 30)
    if component == "rising_share":
        return int(closes[-1] > closes[-2])
    return int(closes[-1] * len(closes) > sum(closes))


def calculate_temperature(
    universe: dict[str, dict[date, Bar]],
    sessions: list[date],
    indicators: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, float | None], dict[str, dict[str, object]]]:
    """Calculate percentage shares and RSI net points with per-component coverage."""
    high_cutoff = sessions[-1] - timedelta(weeks=52)
    high_sessions = [day for day in sessions if day > high_cutoff]
    values: dict[str, float | None] = {}
    counts: dict[str, dict[str, object]] = {}
    for component in COMPONENTS:
        excluded: Counter[str] = Counter()
        checked = numerator = 0
        for symbol, series in universe.items():
            result = _evaluate(
                component,
                series,
                sessions,
                high_sessions,
                indicators.get(symbol) if indicators is not None else None,
            )
            if isinstance(result, str):
                excluded[result] += 1
            else:
                checked += 1
                numerator += result
        counts[component] = {"checked": checked, "excluded": dict(excluded)}
        values[component] = numerator * 100 / checked if checked else None
    return values, counts


def composite(values: dict[str, float | None]) -> float | None:
    components = [values[name] for name in COMPONENTS]
    if any(value is None for value in components):
        return None
    return (50 + sum(value for value in components if value is not None)) / 5


# A single statement gives the universe, candles and official overlay one MVCC
# snapshot. Explicit KST bounds preserve chunk pruning on the candle hypertable.
_INPUTS = text("""
    WITH complete_lists AS (
        SELECT count(DISTINCT market) = 2 AS both_complete
        FROM public.krx_official_daily_market_completions
        WHERE session_date = :session_date AND row_count > 0 AND rejected_count = 0
          AND first_received_at <= statement_timestamp()
    )
    -- hk 8568: matching opens preserve the adjusted candle price basis.
    SELECT u.symbol, c.time, c.ingested_at, c.first_received_at,
           statement_timestamp() AS input_basis_at,
           u.delist_date, lists.both_complete,
           evidence.symbol AS official_symbol,
           evidence.market = lower(u.exchange) AS official_matches_market,
           evidence.volume AS official_volume,
           evidence.first_received_at AS official_received_at,
           COALESCE(o.close_price, c.close) AS close,
           COALESCE(o.high_price, c.high) AS high
    FROM public.kr_symbol_universe AS u
    CROSS JOIN complete_lists AS lists
    LEFT JOIN public.krx_official_daily AS evidence
      ON evidence.symbol = u.symbol AND evidence.session_date = :session_date
      AND evidence.first_received_at <= statement_timestamp()
    LEFT JOIN public.kr_candles_1d AS c
      ON c.symbol = u.symbol AND c.venue = 'KRX'
      AND c.time >= :start AND c.time < :end
    LEFT JOIN public.krx_official_daily AS o
      ON o.symbol = u.symbol AND o.market = lower(u.exchange)
      AND o.session_date = (c.time AT TIME ZONE 'Asia/Seoul')::date
      AND o.first_received_at <= statement_timestamp()
      AND c.open = o.open_price AND o.open_price > 0
      AND o.high_price > 0 AND o.low_price > 0 AND o.close_price > 0
    WHERE u.is_active AND u.security_type = 'STOCK'
      AND u.exchange IN ('KOSPI', 'KOSDAQ')
    ORDER BY u.symbol, c.time, c.ingested_at
""")


def _documented_no_bar(row: Row, day: date) -> bool:
    volume = row.official_volume
    if volume is not None and volume > 0:
        return False
    if row.delist_date is not None and row.delist_date <= day:
        return True
    return row.both_complete and (
        row.official_symbol is None
        or (
            row.official_matches_market
            and volume == 0
            and row.official_received_at is not None
            and kr_daily_bar_kst_date(row.official_received_at) > day
        )
    )


async def build_snapshot(
    db: AsyncSession, day: date, *, backfilled: bool, require_complete: bool = False
) -> dict[str, object] | None:
    # Keep a full 52 calendar weeks and up to 250 trailing sessions for RSI.
    schedule = trading_sessions_in_range("kr", day - timedelta(days=400), day)
    if not schedule or schedule[-1] != day:
        return None
    start = min(schedule[-RSI_HISTORY:][0], day - timedelta(weeks=52))
    sessions = [session for session in schedule if session >= start]
    input_basis_at = None
    result = await db.execute(
        _INPUTS,
        {
            "session_date": day,
            "start": datetime.combine(sessions[0], time.min, tzinfo=KST),
            "end": datetime.combine(day + timedelta(days=1), time.min, tzinfo=KST),
        },
    )
    universe: dict[str, dict[date, Bar]] = {}
    session_days = set(sessions)
    documented_no_bar: set[str] = set()
    for row in result:
        input_basis_at = row.input_basis_at
        if row.symbol not in universe:
            universe[row.symbol] = {}
            if require_complete and _documented_no_bar(row, day):
                documented_no_bar.add(row.symbol)
        series = universe[row.symbol]
        if row.time is None:
            continue
        session_day = kr_daily_bar_kst_date(row.time)
        if session_day not in session_days:
            continue
        received_at = max(row.ingested_at, row.first_received_at or row.ingested_at)
        series[session_day] = Bar(
            row.close,
            row.high,
            kr_daily_bar_kst_date(row.ingested_at) > session_day
            and received_at <= input_basis_at,
        )
    settled = {
        symbol
        for symbol, series in universe.items()
        if day in series and series[day].settled
    }
    if input_basis_at is None or not settled:
        return None
    if require_complete and universe.keys() - settled - documented_no_bar:
        return None
    indicators = {
        row["symbol"]: row
        for row in await read_optional_daily_indicators(
            db, "kr", sorted(settled), day, input_basis_at
        )
    }
    values, counts = calculate_temperature(universe, sessions, indicators)
    return {
        "session_date": day,
        **values,
        "counts": counts,
        "composite": composite(values),
        "composite_basis": COMPOSITE_BASIS,
        "definition_version": DEFINITION_VERSION,
        "computed_at": datetime.now(KST),
        "input_basis_at": input_basis_at,
        "backfilled": backfilled,
    }


_INSERT = text("""
    INSERT INTO public.kr_market_temperature (
        session_date, long_trend, short_trend, rising_share, near_high,
        overheat_minus_oversold, counts, composite, composite_basis, definition_version,
        computed_at, input_basis_at, backfilled
    ) VALUES (
        :session_date, :long_trend, :short_trend, :rising_share, :near_high,
        :overheat_minus_oversold, CAST(:counts AS jsonb), :composite, :composite_basis,
        :definition_version, :computed_at, :input_basis_at, :backfilled
    )
    ON CONFLICT (session_date, definition_version) DO NOTHING
    RETURNING session_date
""")


async def snapshot_exists(db: AsyncSession, day: date) -> bool:
    result = await db.execute(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM public.kr_market_temperature
                WHERE session_date = :session_date AND definition_version = :definition_version
            )
        """),
        {"session_date": day, "definition_version": DEFINITION_VERSION},
    )
    return result.scalar_one()


async def insert_snapshot(db: AsyncSession, snapshot: dict[str, object]) -> bool:
    result = await db.execute(
        _INSERT, {**snapshot, "counts": json.dumps(snapshot["counts"])}
    )
    return result.scalar_one_or_none() is not None


async def read_snapshots(
    db: AsyncSession, start: date, end: date
) -> list[dict[str, object]]:
    result = await db.execute(
        text("""
            SELECT session_date, long_trend, short_trend, rising_share, near_high,
                   overheat_minus_oversold, counts, composite, composite_basis,
                   definition_version, computed_at, input_basis_at, backfilled
            FROM public.kr_market_temperature
            WHERE session_date BETWEEN :start AND :end
            ORDER BY session_date, definition_version
        """),
        {"start": start, "end": end},
    )
    return [dict(row) for row in result.mappings()]

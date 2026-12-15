"""Append-only materialization of settled equity daily candle indicators."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from statistics import median
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.services.daily_candles.constants import (
    DAILY_CANDLE_SYNC_BARS_US,
    KR_OFFICIAL_RECONCILE_DAYS,
)
from app.services.daily_candles.read_service import get_calendar, latest_settled_session
from app.services.kr_signals import rules
from app.services.kr_signals.definitions import DEFINITIONS_V1, HIGH52, VOL
from app.services.kr_signals.pipeline import assemble_universe, session_window
from app.services.market_events.session_calendar import (
    Market,
    is_trading_session,
    regular_session_bounds,
    trading_sessions_in_range,
)
from app.services.technical_math import (
    calculate_atr,
    calculate_rsi_series,
    indicator_input_fingerprint,
)

logger = logging.getLogger(__name__)

DEFINITION_VERSION = 2
MARKETS = {
    "kr": ("XKRX", ZoneInfo("Asia/Seoul"), "kr_candles_1d", "venue"),
    "us": ("XNYS", UTC, "us_candles_1d", "exchange"),
}
LOOKBACK = 255
INDICATOR_BARS = 250
SMA_PERIODS = [20, 60, 120, 200]
RETURN_PERIODS = {"1w": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 252}
KEY = "market, symbol, venue, session_date, definition_version, input_fingerprint"

NUMERIC_FIELDS = (
    "close",
    "rsi14",
    "sma20",
    "sma60",
    "sma120",
    "sma200",
    "high52",
    "low52",
    "atr14",
    "return_1w",
    "return_1m",
    "return_3m",
    "return_6m",
    "return_1y",
    "median_turnover20",
    "volume_ratio20",
)


def _row_chunks(rows: list[dict[str, Any]], size: int):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def project_indicators(bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Project an ascending, single-symbol candle window into insert values."""
    count = len(bars)
    values: dict[str, Any] = {"bars_used": count}
    missing: dict[str, str] = {}
    values["missing_reasons"] = missing

    def series(field: str) -> list[Decimal]:
        return [
            Decimal(str(bar[field])) if bar.get(field) is not None else Decimal("NaN")
            for bar in bars
        ]

    def store(name: str, value: Decimal | float | int | None, reason: str) -> None:
        if value is not None and not isinstance(value, int):
            value = Decimal(str(value))
        if value is None or (isinstance(value, Decimal) and not value.is_finite()):
            values[name] = None
            missing[name] = reason
        else:
            values[name] = value

    close, high, low = (series(field) for field in ("close", "high", "low"))
    volume, turnover = (series(field) for field in ("volume", "value"))
    current = close[-1] if close else Decimal("NaN")
    store("close", current, "invalid_input")

    frame = pd.DataFrame({"close": close, "high": high, "low": low}, dtype=float)
    tail = frame.tail(INDICATOR_BARS)
    values["rsi_input_fingerprint"] = indicator_input_fingerprint(tail, ("close",))
    values["atr_input_fingerprint"] = indicator_input_fingerprint(
        tail, ("high", "low", "close")
    )
    rsi = calculate_rsi_series(tail["close"]).iat[-1] if count >= 15 else None
    store("rsi14", rsi, "insufficient_history" if count < 15 else "undefined")
    atr = calculate_atr(tail["high"], tail["low"], tail["close"])["14"]
    store("atr14", atr, "insufficient_history" if count < 15 else "invalid_input")

    for period in SMA_PERIODS:
        window = close[-period:]
        value = (
            sum(window) / period
            if count >= period and all(x.is_finite() for x in window)
            else None
        )
        store(
            f"sma{period}",
            value,
            "insufficient_history" if count < period else "invalid_input",
        )

    for label, observations, extreme in (("high", high, max), ("low", low, min)):
        window = observations[-252:]
        if count < 200 or not all(x.is_finite() for x in window):
            reason = "insufficient_history" if count < 200 else "invalid_input"
            store(f"{label}52", None, reason)
            store(f"days_since_{label}52", None, reason)
            continue
        value = extreme(window)
        store(f"{label}52", value, "invalid_input")
        store(f"days_since_{label}52", window[::-1].index(value), "invalid_input")

    for label, period in RETURN_PERIODS.items():
        base = close[-period - 1] if count > period else None
        value = (
            current / base - 1
            if base is not None
            and base.is_finite()
            and base > 0
            and current.is_finite()
            else None
        )
        store(
            f"return_{label}",
            value,
            "insufficient_history" if base is None else "invalid_input",
        )

    window = turnover[-20:]
    store(
        "median_turnover20",
        median(window) if count >= 20 and all(x.is_finite() for x in window) else None,
        "insufficient_history" if count < 20 else "invalid_input",
    )
    baseline = volume[-21:-1]
    ratio = None
    if count >= 21 and all(x.is_finite() for x in volume[-21:]) and volume[-1] > 0:
        average = sum(baseline) / 20
        if average > 0:
            ratio = volume[-1] / average
    store(
        "volume_ratio20", ratio, "insufficient_history" if count < 21 else "no_volume"
    )
    return values


@lru_cache(maxsize=512)
def _us_close(day: date) -> datetime | None:
    bounds = regular_session_bounds("us", day)
    return bounds[1] if bounds is not None else None


@lru_cache(maxsize=256)
def _input_sessions(market: Market, session: date) -> tuple[date, ...]:
    if market == "kr":
        return tuple(session_window(session)[-LOOKBACK:])
    sessions = get_calendar("XNYS").sessions
    stop = sessions.get_loc(pd.Timestamp(session)) + 1
    return tuple(day.date() for day in sessions[max(0, stop - LOOKBACK) : stop])


def project_settled_indicators(
    market: Market, symbol: str, session: date, records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Parse a calendar-aligned candle window and validate each metric's span."""
    zone = MARKETS[market][1]
    sessions = _input_sessions(market, session)
    by_day = {
        datetime.fromisoformat(record["time"]).astimezone(zone).date(): record
        for record in records
    }
    observed = {day: by_day[day] for day in sessions if day in by_day}
    first = next(iter(observed), None)
    invalid = set()
    candles = []
    official = []
    safe_records = []
    for day, record in observed.items():
        evidence = record.get("official")
        try:
            prices = {
                field: Decimal(str(record[field]))
                for field in ("open", "high", "low", "close", "volume", "value")
            }
        except InvalidOperation:
            invalid.add(day)
            continue
        if not all(value.is_finite() for value in prices.values()):
            invalid.add(day)
            continue
        candle = SimpleNamespace(
            **prices,
            symbol=symbol,
            time=datetime.fromisoformat(record["time"]),
            ingested_at=datetime.fromisoformat(record["ingested_at"]),
            first_received_at=(
                datetime.fromisoformat(record["first_received_at"])
                if record["first_received_at"]
                else None
            ),
        )
        if evidence:
            official_prices = {
                key: Decimal(str(evidence[key])) if evidence[key] is not None else None
                for key in (
                    "open_price",
                    "high_price",
                    "low_price",
                    "close_price",
                    "volume",
                )
            }
            if any(
                value is not None and not value.is_finite()
                for value in official_prices.values()
            ):
                invalid.add(day)
                continue
            if (
                official_prices["close_price"] is not None
                and evidence["received_epoch"] is not None
            ):
                official.append(
                    SimpleNamespace(
                        **official_prices,
                        symbol=symbol,
                        session_date=day,
                        first_received_at=datetime.fromtimestamp(
                            evidence["received_epoch"], UTC
                        ),
                    )
                )
        candles.append(candle)
        safe_records.append(record)

    if market == "kr":
        universe = [
            SimpleNamespace(
                symbol=symbol, delist_date=None, krx_trading_suspended=False
            )
        ]
        inputs, _ = assemble_universe(universe, candles, official, session)
        inp = inputs[0]
    else:
        inp = rules.SymbolInput(
            symbol,
            {
                candle.time.astimezone(UTC).date(): rules.Bar(
                    session=candle.time.astimezone(UTC).date(),
                    open=candle.open,
                    high=candle.high,
                    low=candle.low,
                    close=candle.close,
                    volume=candle.volume,
                    settled=(close := _us_close(candle.time.astimezone(UTC).date()))
                    is not None
                    and candle.ingested_at >= close,
                )
                for candle in candles
            },
        )

    values = project_indicators(safe_records)
    values["bars_used"] = len(observed)
    missing = values["missing_reasons"]
    windows = {
        "close": (1, 1),
        "rsi14": (INDICATOR_BARS, 15),
        "atr14": (INDICATOR_BARS, 15),
        "median_turnover20": (20, 20),
        "volume_ratio20": (21, 21),
        **{f"sma{n}": (n, n) for n in SMA_PERIODS},
        **{f"return_{label}": (n + 1, n + 1) for label, n in RETURN_PERIODS.items()},
    }
    extremes = ("high52", "low52", "days_since_high52", "days_since_low52")
    for field in extremes:
        windows[field] = (LOOKBACK if market == "kr" else 252, 200)

    def window_issue(span: int, minimum: int) -> str | None:
        window = [day for day in sessions[-span:] if first is not None and day >= first]
        if invalid.intersection(window):
            return "invalid_bar"
        if len(window) < minimum:
            return "insufficient_history"
        return rules.window_problem(inp.bars, window, first)

    for field, (span, minimum) in windows.items():
        reason = window_issue(span, minimum)
        if reason:
            values[field] = None
            missing[field] = reason

    if market == "kr":
        if not any(field in missing for field in extremes):
            high = rules.evaluate_high52(inp, sessions, DEFINITIONS_V1[HIGH52])
            if high.values is None:
                for field in extremes:
                    values[field] = None
                    missing[field] = high.reason
            else:
                values["high52"] = Decimal(high.values["high_window"])
                values["days_since_high52"] = high.values["days_since_high"]
                lows = [
                    inp.bars[day].low
                    for day in sessions[-high.values["window_sessions"] :]
                ]
                values["low52"] = min(lows)
                values["days_since_low52"] = lows[::-1].index(min(lows))
        if window_issue(21, 21) is None:
            volume = rules.evaluate_vol(inp, sessions, DEFINITIONS_V1[VOL])
            if volume.values is None:
                values["volume_ratio20"] = None
                missing["volume_ratio20"] = volume.reason
            else:
                baseline = [inp.bars[day].volume for day in sessions[-21:-1]]
                values["volume_ratio20"] = inp.bars[session].volume / (
                    sum(baseline) / len(baseline)
                )
                missing.pop("volume_ratio20", None)
    return values


def settled_sessions(market: Market, count: int, *, now: datetime) -> list[date]:
    exchange = MARKETS[market][0]
    last = latest_settled_session(exchange, now=now)
    if last is None:
        return []
    sessions = get_calendar(exchange).sessions
    stop = sessions.get_loc(pd.Timestamp(last)) + 1
    picked = []
    for stamp in reversed(sessions[:stop]):
        day = stamp.date()
        if is_trading_session(market, day):
            picked.append(day)
        if len(picked) == count:
            break
    return picked[::-1]


async def build_daily_indicators(
    db: AsyncSession,
    market: Market,
    session: date,
    *,
    symbols: Sequence[str] | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    max_rows_per_statement: int = 250,
) -> int:
    """Insert changed snapshots for one settled session. The caller commits."""
    exchange, timezone, table, partition = MARKETS[market]
    last = latest_settled_session(exchange, now=now)
    if last is None or session > last or not is_trading_session(market, session):
        return 0
    if max_rows_per_statement <= 0:
        raise ValueError("max_rows_per_statement must be positive")
    if symbols is not None and not symbols:
        return 0
    expected = _input_sessions(market, session)
    zone = timezone.key if isinstance(timezone, ZoneInfo) else "UTC"
    start = datetime.combine(session, time.min, timezone)
    end = start + timedelta(days=1)
    # Serialize materializations in each market before taking the candle
    # snapshot so a slow builder cannot publish old inputs after a newer one.
    if not dry_run:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"daily_indicators:{market}"},
        )

    anchor_filter = "AND symbol IN :symbols" if symbols is not None else ""
    venue_filter = "AND venue = 'KRX'" if market == "kr" else ""
    official_select = "NULL::jsonb AS official"
    official_join = ""
    if market == "kr":
        official_select = """
            CASE WHEN o.symbol IS NOT NULL THEN jsonb_build_object(
                'open_price', o.open_price::text, 'high_price', o.high_price::text,
                'low_price', o.low_price::text, 'close_price', o.close_price::text,
                'volume', o.volume::text, 'received_epoch', extract(epoch FROM o.first_received_at)
            ) END AS official
        """
        official_join = """
            LEFT JOIN public.krx_official_daily o
              ON o.symbol = t.symbol
             AND o.session_date = CAST(b.time AT TIME ZONE 'Asia/Seoul' AS date)
        """
    query = text(f"""
        WITH targets AS (
            SELECT DISTINCT symbol, {partition} AS venue
            FROM public.{table}
            WHERE time >= :start AND time < :end {anchor_filter} {venue_filter}
        ), inputs AS (
            SELECT t.symbol, t.venue, b.*, {official_select}
            FROM targets t
            CROSS JOIN LATERAL (
                SELECT DISTINCT ON (CAST(time AT TIME ZONE :zone AS date))
                    time, open, high, low, close, volume, value, ingested_at, first_received_at
                FROM public.{table}
                WHERE symbol = t.symbol AND {partition} = t.venue
                  AND time >= :input_start AND time < :end
                  AND CAST(time AT TIME ZONE :zone AS date) = ANY(CAST(:sessions AS date[]))
                ORDER BY CAST(time AT TIME ZONE :zone AS date), time DESC
            ) b
            {official_join}
        ), fingerprints AS (
            SELECT symbol, venue, max(ingested_at) AS latest_ingested_at,
                   encode(sha256(convert_to(jsonb_build_array(
                       CAST(:sessions AS date[]),
                       jsonb_agg(jsonb_build_array(
                           extract(epoch FROM time), open, high, low, close, volume, value,
                           extract(epoch FROM ingested_at), extract(epoch FROM first_received_at), official
                       ) ORDER BY time)
                   )::text, 'UTF8')), 'hex') AS input_fingerprint,
                   jsonb_agg(jsonb_build_object(
                       'close', close::text, 'high', high::text, 'low', low::text,
                       'volume', volume::text, 'value', value::text, 'open', open::text,
                       'time', time, 'ingested_at', ingested_at,
                       'first_received_at', first_received_at, 'official', official
                   ) ORDER BY time) AS bars
            FROM inputs
            GROUP BY symbol, venue
        )
        SELECT f.* FROM fingerprints f
        WHERE NOT EXISTS (
            SELECT 1 FROM public.daily_indicators d
            WHERE d.market = :market AND d.symbol = f.symbol AND d.venue = f.venue
              AND d.session_date = :session AND d.definition_version = :version
              AND d.input_fingerprint = f.input_fingerprint
        )
    """)
    params: dict[str, Any] = {
        "start": start,
        "input_start": datetime.combine(expected[0], time.min, timezone),
        "sessions": list(expected),
        "zone": zone,
        "end": end,
        "market": market,
        "session": session,
        "version": DEFINITION_VERSION,
    }
    if symbols is not None:
        query = query.bindparams(bindparam("symbols", expanding=True))
        params["symbols"] = [to_db_symbol(symbol.strip().upper()) for symbol in symbols]
    result = await db.execute(query, params)
    pending = []
    for row in result.mappings():
        values = project_settled_indicators(market, row["symbol"], session, row["bars"])
        values["missing_reasons"] = json.dumps(values["missing_reasons"])
        pending.append(
            {
                **values,
                "market": market,
                "symbol": row["symbol"],
                "venue": row["venue"],
                "session_date": session,
                "definition_version": DEFINITION_VERSION,
                "latest_ingested_at": row["latest_ingested_at"],
                "input_fingerprint": row["input_fingerprint"],
            }
        )
    if pending and not dry_run:
        columns = ", ".join(
            f"{col}_numeric" if col in NUMERIC_FIELDS else col for col in pending[0]
        )
        placeholders = ", ".join(
            f"CAST(:{col} AS jsonb)" if col == "missing_reasons" else f":{col}"
            for col in pending[0]
        )
        statement = text(f"""
                INSERT INTO public.daily_indicators ({columns}) VALUES ({placeholders})
                ON CONFLICT ({KEY}) DO NOTHING
            """)
        for chunk in _row_chunks(pending, max_rows_per_statement):
            await db.execute(statement, chunk)
    return len(pending)


async def _changed_symbols_by_day(
    db: AsyncSession,
    market: Market,
    days: Sequence[date],
    symbols: Sequence[str] | None,
) -> dict[date, list[str]]:
    """Probe the input timestamps once, without constructing candle windows."""
    _, timezone, table, partition = MARKETS[market]
    starts = [datetime.combine(day, time.min, timezone) for day in days]
    ends = [start + timedelta(days=1) for start in starts]
    expected = [_input_sessions(market, day) for day in days]
    input_starts = [
        datetime.combine(window[0], time.min, timezone) for window in expected
    ]
    zone = timezone.key if isinstance(timezone, ZoneInfo) else "UTC"
    venue_filter = "AND c.venue = 'KRX'" if market == "kr" else ""
    symbol_filter = "AND c.symbol IN :symbols" if symbols is not None else ""
    # Official evidence has its own arrival clock and does not advance the bar's
    # ingestion watermark. Compare it with the time the snapshot was computed.
    official_join = ""
    official_received = "NULL::timestamptz"
    official_filter = ""
    if market == "kr":
        official_join = """
            LEFT JOIN public.krx_official_daily o ON o.symbol = c.symbol
              AND o.session_date = CAST(c.time AT TIME ZONE 'Asia/Seoul' AS date)
        """
        official_received = "o.first_received_at"
        official_filter = "OR o.first_received_at > floor.computed_at"
    # Repository revisions atomically advance the live bar's ingested_at to
    # revision.observed_at, so the same scan detects revisions and new bars.
    query = text(f"""
        WITH targets AS MATERIALIZED (
            SELECT DISTINCT c.symbol, c.{partition} AS venue, d.session_date,
                d.input_start, d.day_end
            FROM unnest(CAST(:days AS date[]), CAST(:starts AS timestamptz[]),
                        CAST(:ends AS timestamptz[]),
                        CAST(:input_starts AS timestamptz[]))
                AS d(session_date, day_start, day_end, input_start)
            JOIN public.{table} c ON c.time >= d.day_start AND c.time < d.day_end
            WHERE c.time >= :target_start AND c.time < :window_end
                {venue_filter} {symbol_filter}
        ), watermarks AS MATERIALIZED (
            SELECT t.*, snapshot.latest_ingested_at, snapshot.computed_at
            FROM targets t
            LEFT JOIN LATERAL (
                SELECT i.latest_ingested_at, i.computed_at
                FROM public.daily_indicators i
                WHERE i.market = :market AND i.symbol = t.symbol AND i.venue = t.venue
                  AND i.session_date = t.session_date AND i.definition_version = :version
                ORDER BY i.computed_at DESC, i.input_fingerprint DESC
                LIMIT 1
            ) snapshot ON true
        ), floors AS (
            SELECT symbol, venue, min(latest_ingested_at) AS latest_ingested_at,
                min(computed_at) AS computed_at
            FROM watermarks WHERE latest_ingested_at IS NOT NULL
            GROUP BY symbol, venue
        ), arrivals AS MATERIALIZED (
            SELECT c.symbol, c.{partition} AS venue, c.time, c.ingested_at,
                {official_received} AS official_received_at
            FROM public.{table} c
            JOIN floors floor ON floor.symbol = c.symbol AND floor.venue = c.{partition}
            {official_join}
            WHERE c.time >= :window_start AND c.time < :window_end {venue_filter}
              AND (c.ingested_at > floor.latest_ingested_at {official_filter})
              AND CAST(c.time AT TIME ZONE :zone AS date) = ANY(CAST(:sessions AS date[]))
              AND NOT EXISTS (
                  SELECT 1 FROM public.{table} newer
                  WHERE newer.symbol = c.symbol AND newer.{partition} = c.{partition}
                    AND newer.time > c.time
                    AND newer.time < (
                        CAST(CAST(c.time AT TIME ZONE :zone AS date) + 1 AS timestamp)
                        AT TIME ZONE :zone
                    )
              )
        )
        SELECT session_date, symbol FROM watermarks WHERE latest_ingested_at IS NULL
        UNION
        SELECT t.session_date, t.symbol
        FROM arrivals a
        JOIN watermarks t ON t.symbol = a.symbol AND t.venue = a.venue
          AND a.time >= t.input_start AND a.time < t.day_end
        WHERE a.ingested_at > t.latest_ingested_at OR a.official_received_at > t.computed_at
        ORDER BY session_date, symbol
    """)
    params: dict[str, Any] = {
        "market": market,
        "version": DEFINITION_VERSION,
        "days": list(days),
        "starts": starts,
        "ends": ends,
        "input_starts": input_starts,
        "zone": zone,
        "sessions": sorted({day for window in expected for day in window}),
        "target_start": starts[0],
        "window_start": min(input_starts),
        "window_end": ends[-1],
    }
    if symbols is not None:
        query = query.bindparams(bindparam("symbols", expanding=True))
        params["symbols"] = [to_db_symbol(symbol.strip().upper()) for symbol in symbols]
    result = await db.execute(query, params)
    changed: dict[date, list[str]] = defaultdict(list)
    for day, symbol in result:
        changed[day].append(symbol)
    return changed


async def refresh_daily_indicators(
    db: AsyncSession,
    market: Market,
    session: date,
    *,
    symbols: Sequence[str] | None = None,
    now: datetime | None = None,
    us_horizon: int = DAILY_CANDLE_SYNC_BARS_US,
) -> int:
    """Refresh changed symbols in the settled correction horizon and requested day."""
    if symbols is not None and not symbols:
        return 0
    now = now or datetime.now(UTC)
    last = latest_settled_session(MARKETS[market][0], now=now)
    if last is None or session > last or not is_trading_session(market, session):
        return 0
    if market == "kr":
        start = now.astimezone(MARKETS["kr"][1]).date() - timedelta(
            days=KR_OFFICIAL_RECONCILE_DAYS
        )
        days = trading_sessions_in_range(market, start, last)
    else:
        days = settled_sessions(market, us_horizon, now=now)
    days = sorted({session, *days})
    changed = await _changed_symbols_by_day(db, market, days, symbols)
    count = 0
    for day, group in changed.items():
        count += await build_daily_indicators(db, market, day, symbols=group, now=now)
    return count


async def read_daily_indicators(
    db: AsyncSession,
    market: Market,
    symbols: Sequence[str],
    session: date,
    known_at: datetime,
) -> list[Mapping[str, Any]]:
    """Return the newest visible row for the requested session and each venue."""
    if known_at.tzinfo is None or known_at.utcoffset() is None:
        raise ValueError("known_at must be timezone-aware")
    last = latest_settled_session(MARKETS[market][0], now=known_at)
    if (
        not symbols
        or last is None
        or session > last
        or not is_trading_session(market, session)
    ):
        return []
    numeric = ", ".join(f"{field}_numeric AS {field}" for field in NUMERIC_FIELDS)
    result = await db.execute(
        text(f"""
            SELECT DISTINCT ON (symbol, venue)
                market, symbol, venue, session_date, definition_version,
                computed_at, latest_ingested_at, input_fingerprint, bars_used,
                days_since_high52, days_since_low52, missing_reasons,
                rsi_input_fingerprint, atr_input_fingerprint, {numeric}
            FROM public.daily_indicators
            WHERE market = :market AND symbol IN :symbols
              AND session_date = :session AND definition_version = :version
              AND computed_at < :known_at
            ORDER BY symbol, venue, computed_at DESC, input_fingerprint DESC
        """).bindparams(bindparam("symbols", expanding=True)),
        {
            "market": market,
            "symbols": [to_db_symbol(symbol.strip().upper()) for symbol in symbols],
            "session": session,
            "version": DEFINITION_VERSION,
            "known_at": known_at,
        },
    )
    return list(result.mappings())


async def read_optional_daily_indicators(
    db: AsyncSession,
    market: Market,
    symbols: Sequence[str],
    session: date,
    known_at: datetime,
) -> list[Mapping[str, Any]]:
    """Isolate a cache failure from the caller's primary read/write transaction."""
    if not symbols:
        return []
    try:
        async with db.begin_nested():
            return await read_daily_indicators(db, market, symbols, session, known_at)
    except SQLAlchemyError as exc:
        logger.warning(
            "daily_indicators lookup failed market=%s session=%s error=%s",
            market,
            session,
            type(exc).__name__,
        )
        return []

"""Append-only materialization of settled equity daily candle indicators."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from math import isfinite
from statistics import median
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.services.daily_candles.read_service import get_calendar, latest_settled_session
from app.services.kr_signals import rules
from app.services.kr_signals.definitions import DEFINITIONS_V1, HIGH52, VOL
from app.services.kr_signals.pipeline import assemble_universe, session_window
from app.services.market_events.session_calendar import (
    Market,
    is_trading_session,
    regular_session_bounds,
)
from app.services.technical_math import calculate_atr, calculate_rsi, calculate_sma

DEFINITION_VERSION = 1
MARKETS = {
    "kr": ("XKRX", ZoneInfo("Asia/Seoul"), "kr_candles_1d", "venue"),
    "us": ("XNYS", UTC, "us_candles_1d", "exchange"),
}
LOOKBACK = 255
INDICATOR_BARS = 250
SMA_PERIODS = [20, 60, 120, 200]
RETURN_PERIODS = {"1w": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 252}
KEY = "market, symbol, venue, session_date, definition_version, input_fingerprint"


def project_indicators(bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Project an ascending, single-symbol candle window into insert values."""
    frame = pd.DataFrame(
        bars, dtype=float, columns=["close", "high", "low", "volume", "value"]
    )
    close, high, low = frame["close"], frame["high"], frame["low"]
    volume, turnover = frame["volume"], frame["value"]
    current = close.iat[-1]
    count = len(frame)
    values: dict[str, Any] = {"bars_used": count}
    missing: dict[str, str] = {}
    values["missing_reasons"] = missing

    def store(name: str, value: float | int | None, reason: str) -> None:
        if value is None or not isfinite(value):
            values[name] = None
            missing[name] = reason
        else:
            values[name] = value

    store("close", float(current), "invalid_input")
    rsi = calculate_rsi(close.tail(INDICATOR_BARS))["14"]
    store("rsi14", rsi, "insufficient_history" if count < 15 else "undefined")
    for period, value in calculate_sma(close, SMA_PERIODS).items():
        store(
            f"sma{period}",
            value,
            "insufficient_history" if count < int(period) else "invalid_input",
        )
    atr = calculate_atr(
        high.tail(INDICATOR_BARS), low.tail(INDICATOR_BARS), close.tail(INDICATOR_BARS)
    )["14"]
    store("atr14", atr, "insufficient_history" if count < 15 else "invalid_input")

    for label, series, extreme in (("high", high, max), ("low", low, min)):
        window = list(series.tail(252))
        if count < 200 or not all(map(isfinite, window)):
            reason = "insufficient_history" if count < 200 else "invalid_input"
            store(f"{label}52", None, reason)
            store(f"days_since_{label}52", None, reason)
            continue
        value = extreme(window)
        store(f"{label}52", value, "invalid_input")
        store(f"days_since_{label}52", window[::-1].index(value), "invalid_input")

    for label, period in RETURN_PERIODS.items():
        base = close.iat[-period - 1] if count > period else None
        value = float(current / base - 1) if base is not None and base > 0 else None
        store(
            f"return_{label}",
            value,
            "insufficient_history" if base is None else "invalid_input",
        )

    turnover_window = list(turnover.tail(20))
    store(
        "median_turnover20",
        median(turnover_window)
        if count >= 20 and all(map(isfinite, turnover_window))
        else None,
        "insufficient_history" if count < 20 else "invalid_input",
    )
    baseline = list(volume.iloc[-21:-1])
    ratio = None
    if (
        count >= 21
        and 0 < volume.iat[-1] < float("inf")
        and all(map(isfinite, baseline))
    ):
        total = sum(Decimal(str(value)) for value in baseline)
        if total > 0:
            ratio = float(
                (Decimal(str(volume.iat[-1])) * 20 / total).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            )
    store(
        "volume_ratio20", ratio, "insufficient_history" if count < 21 else "no_volume"
    )
    return values


@lru_cache(maxsize=512)
def _us_close(day: date) -> datetime | None:
    bounds = regular_session_bounds("us", day)
    return bounds[1] if bounds is not None else None


@lru_cache(maxsize=256)
def _us_liquidity_sessions(session: date) -> tuple[date, ...]:
    sessions = get_calendar("XNYS").sessions
    stop = sessions.get_loc(pd.Timestamp(session)) + 1
    return tuple(day.date() for day in sessions[max(0, stop - 21) : stop])


def project_settled_indicators(
    market: Market, symbol: str, session: date, records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply observation and calendar checks before publishing shared indicators."""
    bars = [
        SimpleNamespace(
            **{
                k: v
                for k, v in record.items()
                if k not in {"official", "time", "ingested_at", "first_received_at"}
            },
            symbol=symbol,
            time=datetime.fromisoformat(record["time"]),
            ingested_at=datetime.fromisoformat(record["ingested_at"]),
            first_received_at=(
                datetime.fromisoformat(record["first_received_at"])
                if record["first_received_at"]
                else None
            ),
        )
        for record in records
    ]
    values = project_indicators(records)
    missing = values["missing_reasons"]

    def hide(fields: Sequence[str], reason: str) -> None:
        for field in fields:
            values[field] = None
            missing[field] = reason

    if market == "kr":
        official = [
            SimpleNamespace(
                **{
                    k: v
                    for k, v in record["official"].items()
                    if k not in {"first_received_at", "session_date"}
                },
                first_received_at=datetime.fromisoformat(
                    record["official"]["first_received_at"]
                ),
                session_date=date.fromisoformat(record["official"]["session_date"]),
            )
            for record in records
            if record.get("official")
            and record["official"]["first_received_at"]
            and record["official"]["close_price"] is not None
        ]
        universe = [
            SimpleNamespace(
                symbol=symbol, delist_date=None, krx_trading_suspended=False
            )
        ]
        inputs, _ = assemble_universe(universe, bars, official, session)
        inp = inputs[0]
        sessions = session_window(session)
        high = rules.evaluate_high52(inp, sessions, DEFINITIONS_V1[HIGH52])
        volume = rules.evaluate_vol(inp, sessions, DEFINITIONS_V1[VOL])
        extremes = ("high52", "low52", "days_since_high52", "days_since_low52")
        if high.values is None:
            hide(extremes, high.reason or "invalid_bar")
        else:
            values["high52"] = float(high.values["high_window"])
            values["days_since_high52"] = high.values["days_since_high"]
            window = [
                inp.bars[day].low
                for day in sessions[-int(high.values["window_sessions"]) :]
            ]
            low = min(window)
            values["low52"] = float(low)
            values["days_since_low52"] = window[::-1].index(low)
        if volume.values is None:
            hide(("volume_ratio20",), volume.reason or "invalid_bar")
        else:
            values["volume_ratio20"] = float(volume.values["ratio"])
            missing.pop("volume_ratio20", None)
        unsettled = [
            not inp.bars[bar.time.astimezone(MARKETS["kr"][1]).date()].settled
            for bar in bars
        ]
    else:
        unsettled = [
            (close := _us_close(bar.time.astimezone(UTC).date())) is None
            or bar.ingested_at < close
            for bar in bars
        ]
        for field in ("high52", "low52", "days_since_high52", "days_since_low52"):
            if any(unsettled[-252:]):
                hide((field,), "unsettled_bar")
        expected = _us_liquidity_sessions(session)
        observed = {bar.time.astimezone(UTC).date() for bar in bars}
        first_observed = min(observed)
        for field, count in (("volume_ratio20", 21), ("median_turnover20", 20)):
            required = expected[-count:]
            if any(day >= first_observed and day not in observed for day in required):
                hide((field,), "missing_session_bar")
        if any(unsettled[-21:]):
            hide(("volume_ratio20",), "unsettled_bar")

    windows = {
        "close": 1,
        "rsi14": INDICATOR_BARS,
        "atr14": INDICATOR_BARS,
        "median_turnover20": 20,
        **{f"sma{period}": period for period in SMA_PERIODS},
        **{f"return_{label}": period + 1 for label, period in RETURN_PERIODS.items()},
    }
    for field, count in windows.items():
        if any(unsettled[-count:]):
            hide((field,), "unsettled_bar")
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
) -> int:
    """Insert changed snapshots for one settled session. The caller commits."""
    exchange, timezone, table, partition = MARKETS[market]
    last = latest_settled_session(exchange, now=now)
    if last is None or session > last or not is_trading_session(market, session):
        return 0
    if symbols is not None and not symbols:
        return 0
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
        official_select = "to_jsonb(o) - 'market' AS official"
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
                SELECT time, open, high, low, close, volume, value, ingested_at, first_received_at
                FROM public.{table}
                WHERE symbol = t.symbol AND {partition} = t.venue AND time < :end
                ORDER BY time DESC LIMIT {LOOKBACK}
            ) b
            {official_join}
        ), fingerprints AS (
            SELECT symbol, venue, max(ingested_at) AS latest_ingested_at,
                   min(time) AS first_input_at,
                   jsonb_object_agg(extract(epoch FROM time)::text, jsonb_build_array(
                       extract(epoch FROM ingested_at),
                       extract(epoch FROM CAST(official ->> 'first_received_at' AS timestamptz))
                   )) AS input_receipts,
                   encode(sha256(convert_to(jsonb_agg(
                       jsonb_build_array(extract(epoch FROM time), open, high, low,
                                         close, volume, value, extract(epoch FROM ingested_at), official)
                       ORDER BY time
                   )::text, 'UTF8')), 'hex') AS input_fingerprint,
                   jsonb_agg(jsonb_build_object(
                       'close', close, 'high', high, 'low', low,
                       'volume', volume, 'value', value, 'open', open,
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
                "first_input_at": row["first_input_at"],
                "input_receipts": json.dumps(row["input_receipts"]),
            }
        )
    if pending and not dry_run:
        columns = ", ".join(pending[0])
        placeholders = ", ".join(
            f"CAST(:{col} AS jsonb)"
            if col in {"missing_reasons", "input_receipts"}
            else f":{col}"
            for col in pending[0]
        )
        await db.execute(
            text(f"""
                INSERT INTO public.daily_indicators ({columns}) VALUES ({placeholders})
                ON CONFLICT ({KEY}) DO NOTHING
            """),
            pending,
        )
    return len(pending)


async def refresh_daily_indicators(
    db: AsyncSession,
    market: Market,
    session: date,
    *,
    symbols: Sequence[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Build the target and retry snapshots affected by newer input receipts."""
    _, timezone, table, partition = MARKETS[market]
    if symbols is not None and not symbols:
        return 0
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"daily_indicators:{market}"},
    )
    zone = timezone.key if isinstance(timezone, ZoneInfo) else "UTC"
    official_join = ""
    official_changed = ""
    if market == "kr":
        official_join = """
            LEFT JOIN public.krx_official_daily o
              ON o.symbol = c.symbol
             AND o.session_date = CAST(c.time AT TIME ZONE 'Asia/Seoul' AS date)
        """
        official_changed = """
            OR extract(epoch FROM o.first_received_at) >
               coalesce((d.input_receipts -> (extract(epoch FROM c.time)::text) ->> 1)::numeric, 0)
        """
    result = await db.execute(
        text(f"""
            WITH latest AS (
                SELECT DISTINCT ON (symbol, venue, session_date)
                    symbol, venue, session_date, first_input_at, bars_used, input_receipts
                FROM public.daily_indicators
                WHERE market = :market AND definition_version = :version
                ORDER BY symbol, venue, session_date, computed_at DESC
            )
            SELECT DISTINCT d.symbol, d.session_date
            FROM latest d
            WHERE EXISTS (
                SELECT 1 FROM public.{table} c
                {official_join}
                WHERE c.symbol = d.symbol AND c.{partition} = d.venue
                  AND (d.bars_used < {LOOKBACK} OR c.time >= d.first_input_at)
                  AND c.time < ((d.session_date + 1)::timestamp AT TIME ZONE :zone)
                  AND (
                    extract(epoch FROM c.ingested_at) >
                        coalesce((d.input_receipts -> (extract(epoch FROM c.time)::text) ->> 0)::numeric, 0)
                    {official_changed}
                  )
            )
        """),
        {
            "market": market,
            "version": DEFINITION_VERSION,
            "zone": zone,
        },
    )
    affected: dict[date, set[str]] = {}
    for symbol, day in result:
        affected.setdefault(day, set()).add(symbol)
    count = await build_daily_indicators(db, market, session, symbols=symbols, now=now)
    for day, changed in sorted(affected.items()):
        if day != session or (symbols is not None and not changed.issubset(symbols)):
            count += await build_daily_indicators(
                db, market, day, symbols=sorted(changed), now=now
            )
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
    result = await db.execute(
        text("""
            SELECT DISTINCT ON (symbol, venue) *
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

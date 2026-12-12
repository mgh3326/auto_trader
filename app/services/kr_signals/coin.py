"""Confirmed Upbit KRW signals over closed UTC daily candles."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_signals import rules
from app.services.kr_signals.definitions import (
    DEFINITIONS_V1,
    HIGH52,
    MIN_SESSION_COVERAGE,
    RS,
)
from app.services.kr_signals.pipeline import (
    RunPlan,
    SignalsRefused,
    coverage,
    required_sessions,
)
from app.services.upbit_krw_strategy.universe import exclusion_reason

UNIVERSE_BASIS = "crypto_instruments:upbit/spot/KRW; stable_list excluded"
_IMPLEMENTATIONS = {
    "high52": "252 UTC days; minimum 200 closed bars",
    "vol": "Prior 20 UTC days, measured in base units",
    "rs": "UTC calendar-month anchors; minimum 200 closed bars; mid-rank across eligible Upbit KRW pairs",
}
DEFINITIONS = {
    name: replace(
        definition,
        inference={**definition.inference, "implementation": _IMPLEMENTATIONS[name]},
    )
    for name, definition in DEFINITIONS_V1.items()
}
for _signal in (HIGH52, RS):
    _definition = DEFINITIONS[_signal]
    DEFINITIONS[_signal] = replace(
        _definition,
        params={**_definition.params, "minimum_closed_sessions": 200},
    )

_INPUTS = text("""
    SELECT i.venue_symbol AS symbol, i.base_asset, i.status, c.time,
           c.open, c.high, c.low, c.close, c.base_volume, c.is_closed,
           c.ingested_at, c.first_received_at
    FROM public.crypto_instruments i
    LEFT JOIN public.crypto_candles_1d c
        ON c.instrument_id = i.id AND c.time >= :start AND c.time < :end
    WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = 'KRW'
      AND (i.listed_at IS NULL OR i.listed_at < :end)
      AND (i.delisted_at >= :end OR (i.delisted_at IS NULL AND i.status <> 'delisted'))
    ORDER BY i.venue_symbol, c.time
""")


def session_window(day: date) -> tuple[date, ...]:
    oldest = min(
        day - timedelta(days=required_sessions(DEFINITIONS) - 1),
        *rules.rs_anchor_dates(day, DEFINITIONS[RS].params["horizon_months"]),
    )
    return tuple(oldest + timedelta(days=i) for i in range((day - oldest).days + 1))


def plan_rows(rows: Iterable[Any], sessions: tuple[date, ...], today: date) -> RunPlan:
    day = sessions[-1]
    inputs: dict[str, rules.SymbolInput] = {}
    series: dict[str, dict[date, rules.Bar]] = {}
    for row in rows:
        if exclusion_reason(row.base_asset) == "stable_list":
            continue
        if row.symbol not in inputs:
            series[row.symbol] = {}
            inputs[row.symbol] = rules.SymbolInput(
                row.symbol, series[row.symbol], suspended=row.status == "halted"
            )
        if row.time is None:
            continue
        utc = row.time.astimezone(UTC)
        session = utc.date()
        if utc.time() != time.min or not sessions[0] <= session <= day:
            continue
        series[row.symbol][session] = rules.Bar(
            session=session,
            open=row.open,
            high=row.high,
            low=row.low,
            close=row.close,
            volume=row.base_volume,
            ingested_at=row.ingested_at,
            settled=row.is_closed,
            close_source="crypto_candles_1d",
            received_at=row.first_received_at or row.ingested_at,
        )
    universe = list(inputs.values())
    share = coverage(universe, day)
    if share is None or share < MIN_SESSION_COVERAGE:
        raise SignalsRefused("collection_incomplete")
    result = rules.compute_session(universe, sessions, DEFINITIONS)
    counts = {**result.counts, "inputs": {"session_coverage": format(share, ".4f")}}
    return RunPlan(
        day, sessions, result, counts, day != today - timedelta(days=1), DEFINITIONS
    )


async def plan_session(db: AsyncSession, day: date, *, today: date) -> RunPlan:
    if day >= today:
        raise SignalsRefused("session_not_settled")
    sessions = session_window(day)
    rows = (
        await db.execute(
            _INPUTS,
            {
                "start": datetime.combine(sessions[0], time.min, UTC),
                "end": datetime.combine(day + timedelta(days=1), time.min, UTC),
            },
        )
    ).all()
    return plan_rows(rows, sessions, today)

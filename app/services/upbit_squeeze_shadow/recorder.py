"""Read certified Upbit inputs and append sealed squeeze observations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.upbit_squeeze_shadow import writer
from app.services.upbit_squeeze_shadow.rules import (
    BAR,
    MINUTE,
    Bar15m,
    MinuteCandle,
    build_15m_bars,
    evaluate_states,
    realized_variance,
    utc_floor,
)

DEFAULT_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-XRP")
SUPPORTED_MARKETS = frozenset(DEFAULT_MARKETS)
PRE_REGISTERED_MARKET = "KRW-BTC"
LOOKBACK_BARS = 120
EARLIEST_START = datetime(2026, 11, 29, tzinfo=UTC)
WINDOW_END = datetime(2027, 1, 24, tzinfo=UTC)
MINIMUM_WEEKS = timedelta(weeks=8)
MINIMUM_RELEASES = 30
LABEL_DURATION = timedelta(minutes=60)


def _preserve_recorded_unknown(
    bars: Sequence[Bar15m], unknown_reasons: dict[datetime, str | None]
) -> list[Bar15m]:
    """Keep immutable missing verdicts and complete warmup-short inputs."""
    return [
        replace(bar, open=None, high=None, low=None, close=None, complete=False)
        if unknown_reasons.get(bar.open_at) == "missing_minutes"
        else bar
        for bar in bars
    ]


def _covers(intervals: Sequence, start: datetime, end: datetime) -> bool:
    return any(
        row.covered_from <= start and end <= row.covered_until for row in intervals
    )


async def _read_minutes(
    session: AsyncSession, instrument_id: int, start: datetime, end: datetime
) -> list[MinuteCandle]:
    rows = await session.execute(
        text("""
            SELECT time, open, high, low, close FROM public.crypto_candles_1m
            WHERE instrument_id = :instrument_id AND is_closed
              AND time >= :start AND time < :end
            ORDER BY time
        """),
        {"instrument_id": instrument_id, "start": start, "end": end},
    )
    return [
        MinuteCandle(
            row.time,
            Decimal(row.open),
            Decimal(row.high),
            Decimal(row.low),
            Decimal(row.close),
        )
        for row in rows
    ]


async def activate(session: AsyncSession) -> dict[str, Any]:
    await session.execute(text("SELECT pg_advisory_xact_lock(7266, 0)"))
    await session.execute(
        text("""
        INSERT INTO research.upbit_squeeze_shadow_activation DEFAULT VALUES
        ON CONFLICT (singleton) DO NOTHING
    """)
    )
    await session.commit()
    return {"markets": []}


async def _close_window(
    session: AsyncSession, effective_start: datetime | None
) -> None:
    enough_time = (
        effective_start is not None and WINDOW_END - effective_start >= MINIMUM_WEEKS
    )
    await session.execute(
        text("""
            INSERT INTO research.upbit_squeeze_shadow_closure (status)
            SELECT CASE WHEN :enough_time AND (
                SELECT count(*) FROM research.upbit_squeeze_shadow_bars
                WHERE timing_version = 2 AND market = 'KRW-BTC' AND sample_eligible AND is_release
            ) >= :minimum_releases THEN 'SEALED' ELSE 'INSUFFICIENT_SAMPLE' END
            WHERE clock_timestamp() >= :window_end
            ON CONFLICT (singleton) DO NOTHING
        """),
        {
            "enough_time": enough_time,
            "minimum_releases": MINIMUM_RELEASES,
            "window_end": WINDOW_END,
        },
    )


async def run_once(
    session: AsyncSession,
    *,
    markets: Sequence[str] = DEFAULT_MARKETS,
    commit: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    selected = sorted(set(markets))
    if not selected or not set(selected) <= SUPPORTED_MARKETS:
        raise ValueError("markets must be selected from KRW-BTC, KRW-ETH, KRW-XRP")
    if now is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("now must be timezone-aware")

    # Serialize sealing against decision writers, even across disjoint market selections.
    await session.execute(text("SELECT pg_advisory_xact_lock(7266, 0)"))
    activated_at = (
        await session.execute(
            text("SELECT activated_at FROM research.upbit_squeeze_shadow_activation")
        )
    ).scalar_one_or_none()
    effective_start = (
        max(EARLIEST_START, activated_at) if activated_at is not None else None
    )
    observed_at = (
        now or (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
    )
    closed_end = min(utc_floor(observed_at, 900), WINDOW_END)
    reports: list[dict[str, Any]] = []

    for market in selected:
        if effective_start is None:
            reports.append({"market": market, "error": "activation_required"})
            continue
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:market, 7246))"),
            {"market": market},
        )
        intervals = list(
            await session.execute(
                text("""
                SELECT lower(segment) AS covered_from, upper(segment) AS covered_until
                FROM unnest((
                    SELECT range_agg(tstzrange(covered_from, covered_until, '[)'))
                    FROM public.upbit_minute_collection_coverage WHERE market = :market
                )) AS segments(segment)
            """),
                {"market": market},
            )
        )
        if not intervals:
            reports.append(
                {"market": market, "error": "collector_coverage_unavailable"}
            )
            continue
        instrument_id = (
            await session.execute(
                text("""
                SELECT id FROM public.crypto_instruments
                WHERE venue = 'upbit' AND product = 'spot' AND venue_symbol = :market
            """),
                {"market": market},
            )
        ).scalar_one_or_none()
        if instrument_id is None:
            reports.append({"market": market, "error": "instrument_not_found"})
            continue

        first = utc_floor(effective_start, 900)
        accepted = {
            row.bar_open_at: row
            for row in await session.execute(
                text("""
                    SELECT bar_open_at, state, unknown_reason,
                           sample_eligible AND timing_version = 2 AS sample_eligible
                    FROM research.upbit_squeeze_shadow_bars
                    WHERE market = :market AND bar_open_at >= :start_at AND bar_open_at < :end_at
                """),
                {
                    "market": market,
                    "start_at": first - LOOKBACK_BARS * BAR,
                    "end_at": closed_end,
                },
            )
        }
        pending_opens = set()
        for interval in intervals:
            aligned_start = utc_floor(interval.covered_from, 900)
            if aligned_start < interval.covered_from:
                aligned_start += BAR
            opened = max(first, aligned_start)
            until = min(closed_end, interval.covered_until)
            while opened + BAR <= until:
                if opened not in accepted:
                    pending_opens.add(opened)
                opened += BAR

        if pending_opens:
            warm_start = min(pending_opens) - LOOKBACK_BARS * BAR
            certified_end = max(pending_opens) + BAR
            raw_rows = await _read_minutes(
                session, instrument_id, warm_start - MINUTE, certified_end
            )
            bars = build_15m_bars(raw_rows, start=warm_start, end=certified_end)
            persisted_unknown = {
                opened: row.unknown_reason
                for opened, row in accepted.items()
                if row.state == "UNKNOWN"
            }
            for bar in bars:
                if not _covers(intervals, bar.open_at, bar.close_at):
                    persisted_unknown[bar.open_at] = "missing_minutes"
            bars = _preserve_recorded_unknown(bars, persisted_unknown)
            states = evaluate_states(bars, previous_state=None)
            for state in states:
                if state.open_at not in pending_opens:
                    continue
                prior = accepted.get(state.open_at - BAR)
                prior_start = state.open_at - LABEL_DURATION
                prior_variance = (
                    realized_variance(raw_rows, start=prior_start, end=state.open_at)
                    if _covers(intervals, prior_start - MINUTE, state.open_at)
                    else None
                )
                if commit:
                    decision, _ = await writer.insert_bar(
                        session,
                        {
                            "market": market,
                            "exploratory": market != PRE_REGISTERED_MARKET,
                            "bar_open_at": state.open_at,
                            "bar_close_at": state.close_at,
                            "state": state.state,
                            "unknown_reason": state.reason,
                            "bb_lower": state.bb_lower,
                            "bb_upper": state.bb_upper,
                            "kc_lower": state.kc_lower,
                            "kc_upper": state.kc_upper,
                            "release_transition": bool(
                                prior is not None
                                and prior.sample_eligible
                                and prior.state == "ON"
                                and state.state == "OFF"
                            ),
                            "prior_realized_variance": prior_variance,
                            "effective_start": effective_start,
                            "window_end": WINDOW_END,
                            "slot_deadline": state.close_at + BAR,
                        },
                    )
                    if decision is not None:
                        accepted[state.open_at] = decision

        pending = await writer.pending_events(
            session, settled_before=utc_floor(observed_at, 60), markets=[market]
        )
        covered_events = [
            event
            for event in pending
            if _covers(
                intervals,
                event.label_start_at - MINUTE,
                event.label_start_at + LABEL_DURATION,
            )
        ]
        if covered_events:
            raw_rows = await _read_minutes(
                session,
                instrument_id,
                min(e.label_start_at for e in covered_events) - MINUTE,
                max(e.label_start_at for e in covered_events) + LABEL_DURATION,
            )
            for event in covered_events:
                variance = realized_variance(
                    raw_rows,
                    start=event.label_start_at,
                    end=event.label_start_at + LABEL_DURATION,
                )
                if commit:
                    await writer.insert_outcome(
                        session,
                        market=market,
                        bar_open_at=event.bar_open_at,
                        realized_variance=variance,
                        missing_reason="missing_minutes" if variance is None else None,
                    )

        reports.append({"market": market})

    if commit:
        await _close_window(session, effective_start)
        await session.commit()
    return {"markets": reports}


def operational_summary(report: dict[str, Any]) -> dict[str, object]:
    """Return safe process status; research observations stay in the database."""
    markets = report.get("markets", [])
    return {
        "status": "error" if any("error" in item for item in markets) else "ok",
        "markets": len(markets),
        "errors": sum("error" in item for item in markets),
    }

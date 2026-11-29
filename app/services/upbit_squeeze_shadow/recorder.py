"""Database adapter for the pure hk 7246 squeeze rules (no order surface)."""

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
    Bar15m,
    BarState,
    MinuteCandle,
    build_15m_bars,
    evaluate_states,
    exact_decimal,
    realized_variance,
    utc_floor,
)

DEFAULT_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-XRP")
SUPPORTED_MARKETS = frozenset(DEFAULT_MARKETS)
PRE_REGISTERED_MARKET = "KRW-BTC"
LOOKBACK_BARS = 120


def _minute(row) -> MinuteCandle:
    return MinuteCandle(
        time=row.time,
        open=Decimal(row.open),
        high=Decimal(row.high),
        low=Decimal(row.low),
        close=Decimal(row.close),
    )


def _release_flags(
    states: Sequence[BarState],
    *,
    predecessor: str | None,
    predecessor_eligible: bool,
    observed_at: datetime,
) -> list[tuple[bool, bool]]:
    """Pair release and prospective eligibility using persisted adjacency."""
    flags = []
    prior = predecessor
    for state in states:
        eligible = observed_at < state.close_at + timedelta(minutes=60)
        flags.append(
            (
                eligible
                and predecessor_eligible
                and prior == "ON"
                and state.state == "OFF",
                eligible,
            )
        )
        predecessor_eligible = eligible
        prior = state.state
    return flags


def _preserve_recorded_unknown(
    bars: Sequence[Bar15m], unknown_reasons: dict[datetime, str | None]
) -> list[Bar15m]:
    """Only a missing-minute verdict resets warmup; warmup UNKNOWN bars stay inputs."""
    return [
        replace(bar, open=None, high=None, low=None, close=None, complete=False)
        if unknown_reasons.get(bar.open_at) == "missing_minutes"
        else bar
        for bar in bars
    ]


async def run_once(
    session: AsyncSession,
    *,
    markets: Sequence[str] = DEFAULT_MARKETS,
    commit: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    observed_at = now or datetime.now(UTC)
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    observed_at = observed_at.astimezone(UTC)
    selected = sorted(set(markets))
    if not selected or not set(selected) <= SUPPORTED_MARKETS:
        raise ValueError("markets must be selected from KRW-BTC, KRW-ETH, KRW-XRP")
    closed_end = utc_floor(observed_at, 900)
    minute_end = utc_floor(observed_at, 60)
    settled_before = minute_end - timedelta(minutes=1)
    reports: list[dict[str, Any]] = []

    for market in selected:
        # Serialize each market's read/derive/append sequence, so a contender
        # sees the winner's immutable predecessor before deriving transitions.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:market, 7246))"),
            {"market": market},
        )
        receipt_result = await session.execute(
            text("""SELECT max(covered_before_at) FROM public.upbit_candle_collection_receipts
                   WHERE market=:market"""),
            {"market": market},
        )
        covered_before = receipt_result.scalar_one_or_none()
        if covered_before is None:
            reports.append(
                {"market": market, "error": "collector_coverage_unavailable"}
            )
            continue
        market_closed_end = min(closed_end, utc_floor(covered_before, 900))
        instrument = await session.execute(
            text(
                """SELECT id FROM public.crypto_instruments
                   WHERE venue='upbit' AND product='spot' AND venue_symbol=:market"""
            ),
            {"market": market},
        )
        instrument_id = instrument.scalar_one_or_none()
        if instrument_id is None:
            reports.append({"market": market, "error": "instrument_not_found"})
            continue
        latest_result = await session.execute(
            text(
                """SELECT bar_open_at, state, sample_eligible
                   FROM research.upbit_squeeze_shadow_bars
                   WHERE market=:market ORDER BY bar_open_at DESC LIMIT 1"""
            ),
            {"market": market},
        )
        latest = latest_result.first()
        first_to_record = (
            latest.bar_open_at + BAR if latest else market_closed_end - BAR
        )
        warm_start = first_to_record - LOOKBACK_BARS * BAR
        if first_to_record >= market_closed_end:
            raw_rows = []
        else:
            result = await session.execute(
                text(
                    """SELECT time, open, high, low, close
                       FROM public.crypto_candles_1m
                       WHERE instrument_id=:instrument_id AND is_closed=TRUE
                         AND time >= :warm_start AND time < :minute_end
                       ORDER BY time"""
                ),
                {
                    "instrument_id": instrument_id,
                    "warm_start": warm_start,
                    "minute_end": min(minute_end, covered_before),
                },
            )
            raw_rows = [_minute(row) for row in result]

        full_start = warm_start
        bars = build_15m_bars(raw_rows, start=full_start, end=market_closed_end)
        persisted_result = await session.execute(
            text("""SELECT bar_open_at, unknown_reason FROM research.upbit_squeeze_shadow_bars
                   WHERE market=:market AND state='UNKNOWN'
                     AND bar_open_at >= :start_at AND bar_open_at < :end_at"""),
            {"market": market, "start_at": full_start, "end_at": first_to_record},
        )
        persisted_unknown = {
            row.bar_open_at: row.unknown_reason for row in persisted_result
        }
        bars = _preserve_recorded_unknown(bars, persisted_unknown)
        states = evaluate_states(bars, previous_state=None)
        offset = int((first_to_record - full_start) / BAR)
        rows: list[dict[str, object]] = []
        candidates = states[offset:]
        release_flags = _release_flags(
            candidates,
            predecessor=latest.state if latest else None,
            predecessor_eligible=bool(latest.sample_eligible) if latest else False,
            observed_at=observed_at,
        )
        for bar, state, (release, sample_eligible) in zip(
            bars[offset:], candidates, release_flags, strict=True
        ):
            prior_start = bar.open_at - timedelta(minutes=60)
            prior = realized_variance(raw_rows, start=prior_start, end=bar.open_at)
            rows.append(
                {
                    "market": market,
                    "exploratory": market != PRE_REGISTERED_MARKET,
                    "bar_open_at": state.open_at,
                    "bar_close_at": state.close_at,
                    "first_received_at": observed_at,
                    "state": state.state,
                    "unknown_reason": state.reason,
                    "bb_lower": exact_decimal(state.bb_lower),
                    "bb_upper": exact_decimal(state.bb_upper),
                    "kc_lower": exact_decimal(state.kc_lower),
                    "kc_upper": exact_decimal(state.kc_upper),
                    "is_release": release,
                    "prior_realized_variance": exact_decimal(prior),
                    "sample_eligible": sample_eligible,
                }
            )

        inserted_bars = await writer.insert_bars(session, rows) if commit else 0
        pending = await writer.pending_events(
            session,
            settled_before=min(settled_before, covered_before),
            markets=[market],
        )
        if pending:
            earliest_required = min(
                event.bar_close_at - timedelta(minutes=1) for event in pending
            )
            if not raw_rows or earliest_required < raw_rows[0].time:
                extra = await session.execute(
                    text(
                        """SELECT time, open, high, low, close
                           FROM public.crypto_candles_1m
                           WHERE instrument_id=:instrument_id AND is_closed=TRUE
                           AND time >= :required_start AND time < :minute_end
                           ORDER BY time"""
                    ),
                    {
                        "instrument_id": instrument_id,
                        "required_start": earliest_required,
                        "minute_end": min(minute_end, covered_before),
                    },
                )
                by_time = {row.time: row for row in raw_rows}
                by_time.update({row.time: _minute(row) for row in extra})
                raw_rows = [by_time[key] for key in sorted(by_time)]
        inserted_outcomes = 0
        preview_outcomes = []
        for event in pending:
            end = event.bar_close_at + timedelta(minutes=60)
            value = realized_variance(raw_rows, start=event.bar_close_at, end=end)
            outcome_reason = "missing_minutes" if value is None else None
            outcome = {
                "market": market,
                "bar_open_at": event.bar_open_at,
                "computed_at": observed_at,
                "realized_variance": exact_decimal(value),
                "missing_reason": outcome_reason,
            }
            preview_outcomes.append(outcome)
            if commit:
                inserted_outcomes += await writer.insert_outcome(
                    session,
                    market=market,
                    bar_open_at=event.bar_open_at,
                    computed_at=observed_at,
                    realized_variance=exact_decimal(value),
                    missing_reason=outcome_reason,
                )

        reports.append(
            {
                "market": market,
                "label": "pre_registered"
                if market == PRE_REGISTERED_MARKET
                else "exploratory",
                "mode": "commit" if commit else "dry_run",
                "bars_considered": len(rows),
                "bars_inserted": inserted_bars,
                "release_events": sum(bool(row["is_release"]) for row in rows),
                "outcomes_pending": len(preview_outcomes),
                "outcomes_inserted": inserted_outcomes,
                "outcomes": preview_outcomes,
            }
        )

    if commit:
        await session.commit()
    return {"observed_at": observed_at, "markets": reports}


def operational_summary(report: dict[str, Any]) -> dict[str, object]:
    """Return safe process status; research observations stay in the database."""
    markets = report.get("markets", [])
    return {
        "status": "error" if any("error" in item for item in markets) else "ok",
        "markets": len(markets),
        "errors": sum("error" in item for item in markets),
    }

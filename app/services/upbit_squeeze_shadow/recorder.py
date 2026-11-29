"""Database adapter for the pure hk 7246 squeeze rules (no order surface)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.upbit_squeeze_shadow import writer
from app.services.upbit_squeeze_shadow.rules import (
    BAR,
    MinuteCandle,
    build_15m_bars,
    evaluate_states,
    exact_decimal,
    realized_variance,
    utc_floor,
)

DEFAULT_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-XRP")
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
    closed_end = utc_floor(observed_at, 900)
    minute_end = utc_floor(observed_at, 60)
    settled_before = minute_end - timedelta(minutes=1)
    reports: list[dict[str, Any]] = []

    for market in sorted(set(markets)):
        if not market.startswith("KRW-"):
            raise ValueError("markets must use KRW-* symbols")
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
                """SELECT bar_open_at, state FROM research.upbit_squeeze_shadow_bars
                   WHERE market=:market ORDER BY bar_open_at DESC LIMIT 1"""
            ),
            {"market": market},
        )
        latest = latest_result.first()
        first_to_record = latest.bar_open_at + BAR if latest else closed_end - BAR
        warm_start = first_to_record - LOOKBACK_BARS * BAR
        if first_to_record >= closed_end:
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
                    "minute_end": minute_end,
                },
            )
            raw_rows = [_minute(row) for row in result]

        full_start = warm_start
        bars = build_15m_bars(raw_rows, start=full_start, end=closed_end)
        states = evaluate_states(bars, previous_state=None)
        offset = int((first_to_record - full_start) / BAR)
        rows: list[dict[str, object]] = []
        for bar, state in zip(bars[offset:], states[offset:], strict=True):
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
                    "is_release": state.is_release,
                    "prior_realized_variance": exact_decimal(prior),
                }
            )

        inserted_bars = await writer.insert_bars(session, rows) if commit else 0
        pending = await writer.pending_events(
            session, settled_before=settled_before, markets=[market]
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
                        "minute_end": minute_end,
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

"""Evaluate provisional volume signals from first-received minute bars."""

from datetime import date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.kr_signals.definitions import DEFINITIONS_V1, VOL, decimal_param
from app.services.kr_signals.pipeline import SignalsRefused
from app.services.market_events.session_calendar import trading_sessions_in_range
from app.services.research_candles.session_segment import (
    KR_VENUES,
    KRX_AFTER,
    KRX_REGULAR,
    krx_equity_window,
)

COLLECTION_GRACE = timedelta(minutes=1)
_LOOKBACK = DEFINITIONS_V1[VOL].params["baseline_sessions"]

# Use the same clock cutoff for each session and keep the venue in every key.
# A historic day's rows may arrive later that day, but must already have been
# received by the replay cutoff on the target day.
_MINUTES = text("""
    WITH expected AS (
        SELECT *
        FROM unnest(
            CAST(:expected_times AS timestamptz[]),
            CAST(:expected_days AS date[]),
            CAST(:expected_venues AS text[])
        ) AS m(minute, day, venue)
    ), coverage AS (
        SELECT day, venue, count(*) AS expected_count
        FROM expected GROUP BY day, venue
    ), bars AS (
        SELECT b.symbol, b.venue, b.session_date_kst, b.time AS time_utc, b.retrieved_at,
               count(*) OVER day_venue = c.expected_count AS complete,
               sum(volume) OVER day_venue AS volume,
               max(high) OVER day_venue AS high,
               close
        FROM public.kr_candles_1m_evidence b
        JOIN expected e ON e.minute = b.time AND e.day = b.session_date_kst
            AND e.venue = b.venue
        JOIN coverage c ON c.day = e.day AND c.venue = e.venue
        WHERE b.session_date_kst = ANY(:days)
          AND b.time >= :start AND b.time < :cutoff
          AND b.retrieved_at <= :observed_at
          AND NOT (b.batch_id ILIKE ANY(CAST(:excluded_batches AS text[])))
        WINDOW day_venue AS (PARTITION BY b.symbol, b.venue, b.session_date_kst)
    ), daily AS (
        SELECT DISTINCT ON (symbol, venue, session_date_kst) *
        FROM bars ORDER BY symbol, venue, session_date_kst, time_utc DESC
    ), baseline AS (
        SELECT symbol, venue, count(*) AS sessions,
               avg(volume) AS avg_volume, max(high) AS prior_high
        FROM daily WHERE session_date_kst < :day AND complete
        GROUP BY symbol, venue
    )
    SELECT u.symbol, venues.venue, d.time_utc, d.retrieved_at,
           d.volume, d.high, d.close, d.complete, b.sessions, b.avg_volume, b.prior_high
    FROM public.kr_symbol_universe u
    CROSS JOIN (VALUES ('KRX'), ('NTX')) AS venues(venue)
    LEFT JOIN daily d ON d.symbol = u.symbol AND d.venue = venues.venue
        AND d.session_date_kst = :day
    LEFT JOIN baseline b ON b.symbol = u.symbol AND b.venue = venues.venue
    WHERE u.is_active AND u.security_type = 'STOCK'
      AND u.exchange IN ('KOSPI', 'KOSDAQ')
    ORDER BY u.symbol, venues.venue
""")


def _trading_minutes(venue: str, day: date) -> set[datetime]:
    from app.services.research_candles.session_coverage import (
        expected_minutes_by_segment,
    )

    return {
        minute
        for segment, minutes in expected_minutes_by_segment("kr", venue, day).items()
        if segment != KRX_AFTER
        for minute in minutes
    }


def comparison_days(
    sessions: list[date],
    venue: str,
    lookback: int,
) -> tuple[list[date], list[dict[str, str]]]:
    """Pick sessions by calendar only. A missing stored bar cannot extend the lookback."""
    target = sessions[-1]
    selected = [target]
    excluded = []
    target_minutes = _trading_minutes(venue, target)
    if not target_minutes:
        return selected, excluded
    target_open = min(target_minutes).astimezone(KST).time()
    for day in reversed(sessions[:-1]):
        minutes = _trading_minutes(venue, day)
        if not minutes:
            excluded.append({"date": day.isoformat(), "reason": "calendar_unknown"})
            break
        if min(minutes).astimezone(KST).time() != target_open:
            excluded.append({"date": day.isoformat(), "reason": "different_open_time"})
        else:
            selected.append(day)
            if len(selected) == lookback + 1:
                break
    return selected, excluded


def expected_minutes(
    days_by_venue: dict[str, list[date]], cutoff: datetime
) -> dict[str, list]:
    """Exact minute keys from the exchange calendar, independent of stored labels."""
    columns: dict[str, list] = {
        "expected_times": [],
        "expected_days": [],
        "expected_venues": [],
    }
    for venue, days in days_by_venue.items():
        for day in days:
            clock_cutoff = datetime.combine(day, cutoff.time(), tzinfo=KST)
            # Only continuous trading, ending ten minutes before the KRX close.
            window = krx_equity_window(day, KRX_REGULAR) if venue == "KRX" else None
            if window is not None:
                clock_cutoff = min(clock_cutoff, window[1] - timedelta(minutes=10))
            for minute in sorted(_trading_minutes(venue, day)):
                if minute >= clock_cutoff:
                    break
                columns["expected_times"].append(minute)
                columns["expected_days"].append(day)
                columns["expected_venues"].append(venue)
    return columns


def volume_outcome(row):
    params = DEFINITIONS_V1[VOL].params
    if row.time_utc is None:
        return "not_evaluable", None, "missing_session_bar"
    if row.sessions != _LOOKBACK:
        return "not_evaluable", None, "insufficient_history"
    if not row.complete:
        return "not_evaluable", None, "incomplete_session_coverage"
    if row.volume <= 0 or row.avg_volume <= 0:
        return "not_evaluable", None, "no_volume"
    if row.volume < row.avg_volume * decimal_param(params, "surge_ratio"):
        return "no_signal", None, None
    near_high = row.close >= row.high * decimal_param(params, "near_high_fraction")
    new_high = row.high > row.prior_high
    breakout = near_high and (new_high or not params["require_new_high"])
    return "hit", "breakout" if breakout else "surge", None


async def plan_intraday(session: AsyncSession, observed_at: datetime) -> list[dict]:
    from app.services.research_candles.session_coverage import BACKFILL_BATCH_LIKE

    observed_at = observed_at.astimezone(KST).replace(second=0, microsecond=0)
    cutoff = observed_at - COLLECTION_GRACE
    day = observed_at.date()
    if cutoff.date() != day:
        raise SignalsRefused("before_session")
    days = trading_sessions_in_range("kr", day - timedelta(days=60), day)
    if not days or days[-1] != day:
        raise SignalsRefused("not_a_session")
    if len(days) <= _LOOKBACK:
        raise SignalsRefused("calendar_unknown")
    selected_days = {}
    exclusions = {}
    for venue in KR_VENUES:
        selected_days[venue], exclusions[venue] = comparison_days(
            days, venue, _LOOKBACK
        )
    days = sorted(
        {
            session_day
            for selection in selected_days.values()
            for session_day in selection
        }
    )
    rows = await session.execute(
        _MINUTES,
        {
            "days": days,
            "day": day,
            "start": datetime.combine(days[0], datetime.min.time(), tzinfo=KST),
            "cutoff": cutoff,
            "observed_at": observed_at,
            "excluded_batches": list(BACKFILL_BATCH_LIKE),
            **expected_minutes(selected_days, cutoff),
        },
    )
    results = []
    for row in rows:
        status, stage, reason = volume_outcome(row)
        results.append(
            {
                "basis": "provisional",
                "session_date": day,
                "evaluated_minute": cutoff,
                "bar_minute": row.time_utc,
                "first_received_at": row.retrieved_at,
                "symbol": row.symbol,
                "venue": row.venue,
                "signal": VOL,
                "definition_version": DEFINITIONS_V1[VOL].version,
                "status": status,
                "stage": stage,
                "reason": reason,
                "baseline_exclusions": exclusions[row.venue],
            }
        )
    return results

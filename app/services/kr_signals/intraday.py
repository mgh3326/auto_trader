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
            CAST(:expected_venues AS text[]),
            CAST(:expected_segments AS text[])
        ) AS m(minute, day, venue, segment)
    ), coverage AS (
        SELECT day, venue, count(*) AS expected_count
        FROM expected GROUP BY day, venue
    ), bars AS (
        SELECT b.symbol, b.venue, b.session_date_kst, b.time_utc, b.retrieved_at,
               count(*) OVER day_venue = c.expected_count AS complete,
               sum(volume) OVER day_venue AS volume,
               max(high) OVER day_venue AS high,
               close
        FROM research.kr_candles_1m b
        JOIN expected e ON e.minute = b.time_utc AND e.day = b.session_date_kst
            AND e.venue = b.venue AND e.segment = b.session_segment
        JOIN coverage c ON c.day = e.day AND c.venue = e.venue
        WHERE b.session_date_kst = ANY(:days)
          AND b.time_utc >= :start AND b.time_utc < :cutoff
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


def expected_minutes(days: list[date], cutoff: datetime) -> dict[str, list]:
    """Exact expected minute keys using the collector's session calendar."""
    from app.services.research_candles.session_coverage import (
        expected_minutes_by_segment,
    )

    columns: dict[str, list] = {
        "expected_times": [],
        "expected_days": [],
        "expected_venues": [],
        "expected_segments": [],
    }
    for day in days:
        clock_cutoff = datetime.combine(day, cutoff.time(), tzinfo=KST)
        krx_window = krx_equity_window(day, KRX_REGULAR)
        # KRX continuous trading stops ten minutes before the date-specific
        # close. The closing auction print belongs to the settled daily path.
        krx_cutoff = (
            min(clock_cutoff, krx_window[1] - timedelta(minutes=10))
            if krx_window is not None
            else clock_cutoff
        )
        for venue in KR_VENUES:
            venue_cutoff = krx_cutoff if venue == "KRX" else clock_cutoff
            for segment, minutes in expected_minutes_by_segment(
                "kr", venue, day
            ).items():
                if segment == KRX_AFTER:
                    continue
                for minute in sorted(minutes):
                    if minute < venue_cutoff:
                        columns["expected_times"].append(minute)
                        columns["expected_days"].append(day)
                        columns["expected_venues"].append(venue)
                        columns["expected_segments"].append(segment)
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
    days = days[-(_LOOKBACK + 1) :]
    rows = await session.execute(
        _MINUTES,
        {
            "days": days,
            "day": day,
            "start": datetime.combine(days[0], datetime.min.time(), tzinfo=KST),
            "cutoff": cutoff,
            "observed_at": observed_at,
            "excluded_batches": list(BACKFILL_BATCH_LIKE),
            **expected_minutes(days, cutoff),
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
            }
        )
    return results

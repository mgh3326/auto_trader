"""Evaluate provisional volume signals from first-received minute bars."""

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.kr_signals.definitions import DEFINITIONS_V1, VOL, decimal_param
from app.services.kr_signals.pipeline import SignalsRefused
from app.services.market_events.session_calendar import trading_sessions_in_range

_LOOKBACK = DEFINITIONS_V1[VOL].params["baseline_sessions"]

# Use the same clock cutoff for each session and keep the venue in every key.
# A historic day's rows may arrive later that day, but must already have been
# received by the replay cutoff on the target day.
_MINUTES = text("""
    WITH bars AS (
        SELECT symbol, venue, session_date_kst, time_utc, retrieved_at,
               sum(volume) OVER day_venue AS volume,
               max(high) OVER day_venue AS high,
               close
        FROM research.kr_candles_1m
        WHERE session_date_kst = ANY(:days)
          AND time_utc >= :start AND time_utc < :cutoff
          AND (time_utc AT TIME ZONE 'Asia/Seoul')::time < :clock
          AND retrieved_at <= :cutoff
          AND (venue, session_segment) IN (
              ('KRX', 'KRX_REGULAR'), ('NTX', 'NXT_PRE'),
              ('NTX', 'NXT_OVERLAP'), ('NTX', 'NXT_POST')
          )
        WINDOW day_venue AS (PARTITION BY symbol, venue, session_date_kst)
    ), daily AS (
        SELECT DISTINCT ON (symbol, venue, session_date_kst) *
        FROM bars ORDER BY symbol, venue, session_date_kst, time_utc DESC
    ), baseline AS (
        SELECT symbol, venue, count(*) AS sessions,
               avg(volume) AS avg_volume, max(high) AS prior_high
        FROM daily WHERE session_date_kst < :day
        GROUP BY symbol, venue
    )
    SELECT u.symbol, venues.venue, d.time_utc, d.retrieved_at,
           d.volume, d.high, d.close, b.sessions, b.avg_volume, b.prior_high
    FROM public.kr_symbol_universe u
    CROSS JOIN (VALUES ('KRX'), ('NTX')) AS venues(venue)
    LEFT JOIN daily d ON d.symbol = u.symbol AND d.venue = venues.venue
        AND d.session_date_kst = :day
    LEFT JOIN baseline b ON b.symbol = u.symbol AND b.venue = venues.venue
    WHERE u.is_active AND u.security_type = 'STOCK'
      AND u.exchange IN ('KOSPI', 'KOSDAQ')
    ORDER BY u.symbol, venues.venue
""")


def volume_outcome(row):
    params = DEFINITIONS_V1[VOL].params
    if row.time_utc is None:
        return "not_evaluable", None, "missing_session_bar"
    if row.sessions != _LOOKBACK:
        return "not_evaluable", None, "insufficient_history"
    if row.volume <= 0 or row.avg_volume <= 0:
        return "not_evaluable", None, "no_volume"
    if row.volume < row.avg_volume * decimal_param(params, "surge_ratio"):
        return "no_signal", None, None
    near_high = row.close >= row.high * decimal_param(params, "near_high_fraction")
    new_high = row.high > row.prior_high
    breakout = near_high and (new_high or not params["require_new_high"])
    return "hit", "breakout" if breakout else "surge", None


async def plan_intraday(session: AsyncSession, cutoff: datetime) -> list[dict]:
    cutoff = cutoff.astimezone(KST).replace(second=0, microsecond=0)
    day = cutoff.date()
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
            "clock": cutoff.time(),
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

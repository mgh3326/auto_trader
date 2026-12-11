"""Build and record immutable technical ratings from the daily candle stores."""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.market_events.session_calendar import (
    Market,
    regular_session_bounds,
    trading_sessions_in_range,
)
from app.services.technical_rating import (
    DEFINITION_VERSION,
    HISTORY_LIMIT,
    Bar,
    calculate,
)

TABLE = "public.technical_rating"
# Query text is shared with the operator's read-only evidence export.
DAILY_SQL = {
    "kr": """
        SELECT c.symbol, c.venue AS listing, c.time, c.high, c.low, c.close,
               c.volume, c.ingested_at, statement_timestamp() AS input_basis_at,
               CASE WHEN c.time >= :target_start THEN EXISTS (
                   SELECT 1 FROM public.krx_official_daily AS o
                   WHERE o.symbol = c.symbol
                     AND o.session_date = (c.time AT TIME ZONE 'Asia/Seoul')::date
                     AND o.open_price > 0 AND o.high_price > 0
                     AND o.low_price > 0 AND o.close_price > 0
                     AND (c.open, c.high, c.low, c.close) =
                         (o.open_price, o.high_price, o.low_price, o.close_price)
               ) ELSE false END AS official_match
        FROM public.kr_candles_1d AS c
        WHERE c.time >= :start AND c.time < :end AND c.venue = 'KRX'
        ORDER BY c.symbol, listing, c.time
    """,
    "us": """
        SELECT symbol, exchange AS listing, time, high, low, close, volume, ingested_at,
               statement_timestamp() AS input_basis_at
        FROM public.us_candles_1d
        WHERE time >= :start AND time < :end
        ORDER BY symbol, listing, time
    """,
}
_INSERT = text(f"""
    INSERT INTO {TABLE} (
        market, symbol, listing, session_date, definition_version, input_basis_at,
        computed_at, rating_all, rating_ma, rating_other, votes, missing_reasons
    ) VALUES (
        :market, :symbol, :listing, :session_date, :definition_version, :input_basis_at,
        GREATEST(clock_timestamp(), :input_basis_at), :rating_all, :rating_ma, :rating_other, :votes, :missing_reasons
    )
    ON CONFLICT (market, symbol, listing, session_date, definition_version) DO NOTHING
""").bindparams(
    bindparam("votes", type_=JSONB), bindparam("missing_reasons", type_=JSONB)
)
_READ = text(f"""
    SELECT market, symbol, listing, session_date, definition_version, input_basis_at,
           computed_at, rating_all, rating_ma, rating_other, votes, missing_reasons
    FROM {TABLE}
    WHERE market = :market AND session_date = :day
      AND definition_version = :version
      AND (CAST(:symbol AS text) IS NULL OR symbol = :symbol)
    ORDER BY symbol, listing
""")


def session_bounds(market: Market, day: date) -> dict[date, datetime]:
    sessions = trading_sessions_in_range(market, day - timedelta(days=650), day)[
        -HISTORY_LIMIT:
    ]
    if not sessions or sessions[-1] != day:
        return {}
    if market == "kr":
        # KR writers drop same-day rows even after the after-hours settlement clock.
        return {
            session: datetime.combine(session + timedelta(days=1), time.min, KST)
            for session in sessions
        }
    bounds = {session: regular_session_bounds(market, session) for session in sessions}
    if any(value is None for value in bounds.values()):
        return {}
    return {session: value[1] for session, value in bounds.items() if value is not None}


def session_snapshot(
    rows: Sequence[Mapping[str, Any]],
    market: Market,
    day: date,
    deadlines: Mapping[date, datetime],
) -> dict[str, Any] | None:
    """Use the contiguous settled suffix ending on the requested session."""
    if not rows:
        return None
    zone = KST if market == "kr" else UTC
    by_day = {row["time"].astimezone(zone).date(): row for row in rows}
    last = by_day.get(day)
    if last is None or (market == "kr" and not last["official_match"]):
        return None
    bars = []
    for session, deadline in reversed(list(deadlines.items())):
        row = by_day.get(session)
        if row is None or not deadline <= row["ingested_at"] <= row["input_basis_at"]:
            break
        bars.append(
            Bar(
                *(
                    float(row[field]) if row[field] is not None else float("nan")
                    for field in ("high", "low", "close", "volume")
                )
            )
        )
    if not bars:
        return None
    rating = calculate(bars[::-1])
    return {
        "market": market,
        "symbol": last["symbol"],
        "listing": last["listing"],
        "session_date": day,
        "definition_version": DEFINITION_VERSION,
        "input_basis_at": last["input_basis_at"],
        "rating_all": rating.overall,
        "rating_ma": rating.ma,
        "rating_other": rating.other,
        "votes": rating.votes,
        "missing_reasons": rating.missing_reasons,
    }


async def build_session(
    db: AsyncSession, market: Market, day: date
) -> list[dict[str, Any]]:
    deadlines = session_bounds(market, day)
    if not deadlines or datetime.now(UTC) < deadlines[day]:
        return []
    zone = KST if market == "kr" else UTC
    params = {
        "start": datetime.combine(next(iter(deadlines)), time.min, zone),
        "end": datetime.combine(day + timedelta(days=1), time.min, zone),
    }
    if market == "kr":
        params["target_start"] = datetime.combine(day, time.min, zone)
    rows = await db.stream(text(DAILY_SQL[market]), params)
    snapshots = []
    history: list[Mapping[str, Any]] = []
    previous = None
    try:
        async for row in rows.mappings():
            key = row["symbol"], row["listing"]
            if key != previous and history:
                if snapshot := session_snapshot(history, market, day, deadlines):
                    snapshots.append(snapshot)
                history = []
            history.append(row)
            previous = key
        if snapshot := session_snapshot(history, market, day, deadlines):
            snapshots.append(snapshot)
    finally:
        await rows.close()
    return snapshots


async def insert_session(db: AsyncSession, snapshots: list[dict[str, Any]]) -> None:
    await db.execute(_INSERT, snapshots)


async def record_session(
    db: AsyncSession, market: Market, day: date, *, commit: bool
) -> int:
    snapshots = await build_session(db, market, day)
    if commit and snapshots:
        await insert_session(db, snapshots)
        await db.commit()
    return len(snapshots)


async def read_kr_summary(db: AsyncSession, day: date) -> dict:
    result = await db.execute(
        text(f"""
            SELECT count(*) AS row_count, max(input_basis_at) AS input_basis_at
            FROM {TABLE}
            WHERE market = 'kr' AND session_date = :day AND definition_version = :version
        """),
        {"day": day, "version": DEFINITION_VERSION},
    )
    return dict(result.mappings().one())


async def read_session(
    db: AsyncSession, market: Market, day: date, symbol: str | None
) -> list[dict[str, Any]]:
    result = await db.execute(
        _READ,
        {"market": market, "day": day, "symbol": symbol, "version": DEFINITION_VERSION},
    )
    return [dict(row) for row in result.mappings()]

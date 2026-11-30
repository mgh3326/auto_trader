"""Stored evidence readers and append-only early detection journal."""

from collections import Counter, defaultdict
from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.early_rules import Minute
from app.services.candidate_scoring.policy import Market
from app.services.invest_view_model.kr_preferred_pairs import (
    KRSymbolRow,
    discover_common_preferred_pairs,
)
from app.services.market_events.session_calendar import regular_session_bounds

_KR_MINUTES = """
    SELECT b.symbol, b.venue, b.time_utc AS start, b.retrieved_at AS first_received_at,
           CASE WHEN r.revised_at IS NULL THEN b.source ELSE 'KIS' END AS source,
           COALESCE(r.high, b.high) AS high, COALESCE(r.low, b.low) AS low,
           COALESCE(r.close, b.close) AS close,
           CASE WHEN r.revised_at IS NULL THEN b.value ELSE r.value END AS value,
           r.revised_at
    FROM research.kr_candles_1m b
    LEFT JOIN research.kr_auction_minute_revisions r
        ON (b.time_utc, b.symbol, b.venue) = (r.time_utc, r.symbol, r.venue)
        AND r.revised_at <= :as_of
    WHERE b.symbol IN :symbols AND b.venue = 'KRX'
      AND (b.session_segment = 'KRX_REGULAR' OR (b.time_utc = :closed AND r.revised_at IS NOT NULL))
      AND b.time_utc BETWEEN :opened AND :closed AND b.retrieved_at <= :as_of
      AND b.batch_id NOT ILIKE '%backfill%' AND b.batch_id NOT ILIKE 'promote-%'
"""

_US_MINUTES = """
    SELECT symbol, venue, time_utc AS start, retrieved_at AS first_received_at,
           source, high, low, close, value, NULL AS revised_at
    FROM research.us_candles_1m
    WHERE symbol IN :symbols AND session_segment = 'US_REGULAR'
      AND time_utc >= :opened AND time_utc < :closed AND retrieved_at <= :as_of
      AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
"""

_UPBIT_MINUTES = """
    SELECT i.venue_symbol AS symbol, i.venue, c.time AS start,
           c.source_event_at AS first_received_at, c.source, c.high, c.low,
           c.close, c.quote_volume AS value, NULL AS revised_at
    FROM public.crypto_candles_1m c
    JOIN public.crypto_instruments i ON i.id = c.instrument_id
    WHERE i.venue_symbol IN :symbols AND i.venue = 'upbit' AND i.product = 'spot'
      AND i.quote_asset = 'KRW' AND c.source = 'upbit_rest_1m' AND c.is_closed
      AND c.time >= :opened AND c.time < :closed
      AND c.source_event_at <= :as_of AND c.ingested_at <= :as_of
"""

_PAIR_ROWS = text("""
    SELECT symbol, name, exchange, is_common_share, updated_at
    FROM public.kr_symbol_universe
    WHERE is_active AND updated_at < :cutoff AND created_at < :cutoff
      AND is_common_share IS NOT NULL
""")

_DETECTIONS = "review.candidate_early_detections"
_LABELS = "review.candidate_early_labels"
_DETECTION_COLUMNS = "market, session_date, symbol, rule, detected_at, payload"
_INSERT_DETECTION = text(f"""
    INSERT INTO {_DETECTIONS} ({_DETECTION_COLUMNS})
    VALUES (:market, :session_date, :symbol, :rule, :detected_at, :payload)
    ON CONFLICT (market, session_date, symbol, rule) DO NOTHING
    RETURNING symbol
""").bindparams(bindparam("payload", type_=JSONB))

_INSERT_LABEL = text(f"""
    INSERT INTO {_LABELS} (market, session_date, symbol, rule, kind, label_at, payload)
    VALUES (:market, :session_date, :symbol, :rule, :kind, :label_at, :payload)
    ON CONFLICT (market, session_date, symbol, rule, kind) DO NOTHING
    RETURNING kind
""").bindparams(bindparam("payload", type_=JSONB))


def session_date(market: Market, instant: datetime) -> date:
    zones = {"kr": "Asia/Seoul", "us": "America/New_York"}
    return instant.astimezone(ZoneInfo(zones.get(market, "UTC"))).date()


def session_bounds(market: Market, day: date) -> tuple[datetime, datetime] | None:
    if market in ("kr", "us"):
        return regular_session_bounds(market, day)
    opened = datetime.combine(day, time.min, UTC)
    return opened, opened + timedelta(days=1)


def pair_map(rows: list) -> dict[str, dict[str, datetime]]:
    names = Counter(row["name"].strip() for row in rows)
    by_symbol = {row["symbol"]: row for row in rows if names[row["name"].strip()] == 1}
    pairs = discover_common_preferred_pairs(
        [
            KRSymbolRow(code, row["name"], row["exchange"])
            for code, row in by_symbol.items()
        ],
        include_seed=False,
    )
    result: dict[str, dict[str, datetime]] = defaultdict(dict)
    for pair in pairs:
        common = by_symbol[pair.common_symbol]
        preferred = by_symbol[pair.preferred_symbol]
        if not common["is_common_share"] or preferred["is_common_share"]:
            continue
        if common["exchange"] != preferred["exchange"]:
            continue
        mapped_at = max(common["updated_at"], preferred["updated_at"])
        result[pair.common_symbol][pair.preferred_symbol] = mapped_at
        result[pair.preferred_symbol][pair.common_symbol] = mapped_at
    return result


async def load_pairs(
    db: AsyncSession, cutoff: datetime
) -> dict[str, dict[str, datetime]]:
    return pair_map(list((await db.execute(_PAIR_ROWS, {"cutoff": cutoff})).mappings()))


async def load_minutes(
    db: AsyncSession,
    market: Market,
    symbols: Collection[str],
    opened: datetime,
    closed: datetime,
    as_of: datetime,
) -> dict[str, list[Minute]]:
    sql = {"kr": _KR_MINUTES, "us": _US_MINUTES, "upbit": _UPBIT_MINUTES}.get(market)
    if sql is None or not symbols:
        return {}
    rows = (
        await db.execute(
            text(sql).bindparams(bindparam("symbols", expanding=True)),
            {
                "symbols": sorted(symbols),
                "opened": opened,
                "closed": closed,
                "as_of": as_of,
            },
        )
    ).mappings()
    bars: dict[str, list[Minute]] = defaultdict(list)
    venues: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        symbol = row["symbol"]
        venues[symbol].add(row["venue"])
        bars[symbol].append(
            Minute(
                row["start"],
                row["first_received_at"],
                row["source"],
                row["high"],
                row["low"],
                row["close"],
                row["value"],
                row["revised_at"],
            )
        )
    # A symbol with competing venues has no unambiguous minute series.
    return {
        symbol: series for symbol, series in bars.items() if len(venues[symbol]) == 1
    }


async def append_detections(db: AsyncSession, rows: list[dict]) -> int:
    inserted = 0
    for row in rows:
        result = await db.execute(_INSERT_DETECTION, row)
        inserted += result.scalar_one_or_none() is not None
    return inserted


async def report(db: AsyncSession, market: Market, day: date) -> list[dict]:
    rows = (
        await db.execute(
            text(f"""
        SELECT d.symbol, d.rule, d.detected_at, d.payload,
               COALESCE(jsonb_object_agg(l.kind, l.payload || jsonb_build_object('label_at', l.label_at))
                        FILTER (WHERE l.kind IS NOT NULL), '{{}}') AS labels
        FROM {_DETECTIONS} d
        LEFT JOIN {_LABELS} l USING (market, session_date, symbol, rule)
        WHERE d.market = :market AND d.session_date = :session_date
        GROUP BY d.market, d.session_date, d.symbol, d.rule
        ORDER BY d.detected_at, d.symbol, d.rule
    """),
            {"market": market, "session_date": day},
        )
    ).mappings()
    return [{**row, "detected_at": row["detected_at"].isoformat()} for row in rows]


async def append_labels(db: AsyncSession, rows: list[dict]) -> int:
    inserted = 0
    for row in rows:
        result = await db.execute(_INSERT_LABEL, row)
        inserted += result.scalar_one_or_none() is not None
    return inserted

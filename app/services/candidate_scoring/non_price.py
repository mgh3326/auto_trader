"""Timestamp-qualified non-price inputs shared by scoring runs."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.ranking import Observation
from app.services.collection_usage import record_collection_reader_hits
from app.services.financial_data.legacy_visibility import (
    legacy_cell_commit,
    legacy_cell_visible,
)

_DIRECTION = {"positive": Decimal(1), "neutral": Decimal(0), "negative": Decimal(-1)}

_CONSENSUS = f"""
    WITH candidates AS (
        SELECT e.symbol, e.source, e.observed_date, e.first_received_at AS fetched_at,
               e.created_at, CAST(e.value AS text) AS value_text, e.revision_seq, 1 AS priority
        FROM public.consensus_estimates e
        WHERE e.source IN ('naver', 'fnguide') AND e.symbol IN :symbols
          AND e.metric = '목표주가' AND e.lookback = 'current' AND e.value IS NOT NULL
          AND e.observed_date <= :day
          AND e.first_received_at < :cutoff AND e.created_at < :cutoff
        UNION ALL
        SELECT s.symbol, 'fnguide', s.observed_date, s.fetched_at,
               CASE WHEN v.xmin = s.xmin THEN s.created_at
                    ELSE GREATEST(s.created_at, {legacy_cell_commit("v.xmin")}) END,
               v.value_text, 0, 0
        FROM public.fnguide_snapshots s
        JOIN public.fnguide_values v ON v.snapshot_id = s.id AND {legacy_cell_visible("v.xmin", "s.xmin", ":cutoff")}
        WHERE s.symbol IN :symbols AND s.page = 'Consensus'
          AND v.section = 'consensus' AND v.item_name = '목표주가'
          AND v.column_key = 'VAL1' AND v.value_text IS NOT NULL
          AND s.observed_date <= :day AND s.fetched_at < :cutoff AND s.created_at < :cutoff
    ), latest AS (
        SELECT DISTINCT ON (symbol, source, observed_date) *
        FROM candidates
        ORDER BY symbol, source, observed_date, priority DESC, revision_seq DESC
    ), ranked AS (
        SELECT *, count(*) OVER (PARTITION BY symbol, source) AS days
        FROM latest
    )
    SELECT symbol, source, fetched_at, created_at, value_text
    FROM ranked WHERE days >= 2
    ORDER BY symbol, (source = 'naver') DESC, (fetched_at >= :floor) DESC, observed_date DESC
"""
_EVENTS = """
    SELECT symbol, event_date, category, source, published_at, provider_created_at,
           coalesce(first_received_at, created_at) AS observed_at, updated_at, raw_payload_json->>'impact_hint' AS direction
    FROM public.market_events
    WHERE symbol IN :symbols AND market = :market AND created_at < :cutoff
      AND (first_received_at < :cutoff OR (
          first_received_at IS NULL AND category = 'earnings'
          AND source IN ('finnhub', 'wisefn')
      ))
      AND updated_at < :cutoff AND (revised_at IS NULL OR revised_at < :cutoff)
      AND (
          (category = 'earnings' AND status IN ('scheduled', 'tentative')
           AND event_date BETWEEN :as_of_day AND :end_day)
          OR (category <> 'earnings' AND source IN ('dart', 'naver_disclosure')
              AND event_date <= :as_of_day)
      )
    ORDER BY event_date, observed_at DESC, id DESC
"""
_NEWS = """
    SELECT DISTINCT ON (l.symbol) l.symbol, n.published_at, n.feed_source,
           lower(a.sentiment::text) AS direction,
           greatest(n.first_received_at, l.first_seen_at AT TIME ZONE 'UTC',
                    a.created_at AT TIME ZONE 'UTC', a.updated_at AT TIME ZONE 'UTC',
                    l.updated_at AT TIME ZONE 'UTC') AS observed_at
    FROM public.symbol_news_relevance l
    JOIN public.news_articles n ON n.id = l.article_id
    JOIN public.news_analysis_results a ON a.article_id = n.id
    WHERE l.symbol IN :symbols AND l.market = :market
      AND l.status = 'confirmed' AND l.first_seen_at < :naive_cutoff AND l.updated_at < :naive_cutoff
      AND n.first_received_at < :cutoff AND n.published_at <= :cutoff
      AND n.revised_at IS NULL
      AND a.created_at < :naive_cutoff AND (a.updated_at IS NULL OR a.updated_at < :naive_cutoff)
    ORDER BY l.symbol, n.published_at DESC, a.created_at DESC, a.id DESC
"""

_PENDING_NEWS = """
    SELECT l.symbol,
           CASE WHEN bool_or(l.updated_at >= :naive_cutoff
                             OR l.judged_at >= :naive_cutoff)
                THEN NULL
                ELSE count(*) FILTER (WHERE l.status = 'pending')
           END AS pending_news
    FROM public.symbol_news_relevance l
    JOIN public.news_articles n ON n.id = l.article_id
    WHERE l.symbol IN :symbols AND l.market = :market
      AND l.first_seen_at < :naive_cutoff
      AND n.first_received_at < :cutoff AND n.published_at >= :floor
      AND n.published_at < :cutoff
    GROUP BY l.symbol
"""


async def _fetch(db: AsyncSession, query: str, params: dict[str, Any]) -> list[Any]:
    statement = text(query).bindparams(bindparam("symbols", expanding=True))
    return list((await db.execute(statement, params)).mappings().all())


async def add_non_price(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, int | None]:
    local_zone = ZoneInfo("America/New_York" if market == "us" else "Asia/Seoul")
    day = cutoff.astimezone(local_zone).date()
    common = {"symbols": sorted(values), "market": market, "cutoff": cutoff}
    if market == "kr":
        floor = cutoff - timedelta(days=30)
        recent = await _fetch(db, _CONSENSUS, {**common, "floor": floor, "day": day})
        if recent:
            await record_collection_reader_hits("consensus_estimates", kind="strategy")
        latest = {}
        for row in recent:
            symbol = row["symbol"]
            source = row.get("source", "fnguide")
            current = latest.setdefault((symbol, source), row)
            stale = min(row["fetched_at"], current["fetched_at"]) < floor
            existing = values[symbol].get("consensus_revision")
            if current is row or (
                existing is not None and (not existing.stale or stale)
            ):
                continue
            try:
                before = Decimal(row["value_text"])
                after = Decimal(current["value_text"])
            except InvalidOperation:
                if not stale:
                    raise
                continue
            if before.is_finite() and after.is_finite() and before > 0 and after > 0:
                values[symbol]["consensus_revision"] = Observation(
                    after / before - 1,
                    current["fetched_at"],
                    max(
                        row["fetched_at"],
                        row["created_at"],
                        current["fetched_at"],
                        current["created_at"],
                    ),
                    f"{source}:target_price",
                    stale=stale,
                )

    if market in ("kr", "us"):
        events = await _fetch(
            db,
            _EVENTS,
            {
                **common,
                "as_of_day": day,
                "end_day": day + timedelta(days=30),
            },
        )
        sources = {
            f"market_events:{row['source']}"
            for row in events
            if row["source"] in {"dart", "naver_disclosure"}
        }
        await record_collection_reader_hits(*sorted(sources), kind="strategy")
        for row in events:
            observed = max(row["observed_at"], row["updated_at"])
            event_at = row["published_at"] or row["provider_created_at"]
            if event_at is None and row["category"] == "earnings":
                event_at = observed
            if event_at is None or event_at >= cutoff:
                continue
            distance = (row["event_date"] - day).days
            symbol_values = values[row["symbol"]]
            if row["category"] == "earnings" and distance >= 0:
                symbol_values.setdefault(
                    "earnings_distance",
                    Observation(Decimal(distance), event_at, observed, row["source"]),
                )
            elif row["direction"] in _DIRECTION and distance <= 0:
                stale = distance < -7
                previous = symbol_values.get("disclosure_direction")
                if previous is None or (not stale, event_at) > (
                    not previous.stale,
                    previous.event_at,
                ):
                    symbol_values["disclosure_direction"] = Observation(
                        _DIRECTION[row["direction"]],
                        event_at,
                        observed,
                        row["source"],
                        stale=stale,
                    )

    news_cutoff = cutoff.astimezone(UTC).replace(tzinfo=None)
    news_market = "crypto" if market in ("upbit", "binance") else market
    news_params = {
        **common,
        "market": news_market,
        "naive_cutoff": news_cutoff,
        "floor": cutoff - timedelta(days=7),
    }
    for row in await _fetch(db, _NEWS, news_params):
        if row["direction"] in _DIRECTION:
            values[row["symbol"]]["news_direction"] = Observation(
                _DIRECTION[row["direction"]],
                row["published_at"],
                row["observed_at"],
                row["feed_source"],
                stale=row["published_at"] < news_params["floor"],
            )
    pending_news = await _fetch(db, _PENDING_NEWS, news_params)
    if market == "kr" and (
        pending_news or any("news_direction" in item for item in values.values())
    ):
        await record_collection_reader_hits("news_articles:kr", kind="strategy")
    return {row["symbol"]: row["pending_news"] for row in pending_news}

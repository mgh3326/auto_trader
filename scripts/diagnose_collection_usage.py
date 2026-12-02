#!/usr/bin/env python3
"""Read-only seven-day collection volume and reader-use diagnostic.

Runs in a READ ONLY transaction, uses an 8 second PostgreSQL statement timeout,
and only issues SELECT statements. No schedule or database writes are created.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

logger = logging.getLogger(__name__)
_KST = ZoneInfo("Asia/Seoul")

# The SQL fragments are source-controlled constants. Every query is filtered to
# the same seven-day window and returns a single aggregate row per observed day.
_COLLECTIONS: dict[str, dict[str, str | None]] = {
    "research.kr_candles_1m": {
        "day": "session_date_kst",
        "symbol": "symbol",
        "late": "CASE WHEN batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%' THEN retrieved_at > time_utc + interval '70 seconds' END",
        "bar_time": "time_utc",
        "partition": "venue",
    },
    "research.us_candles_1m": {
        "day": "session_date",
        "symbol": "symbol",
        "late": "CASE WHEN batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%' THEN retrieved_at > time_utc + interval '70 seconds' END",
        "bar_time": "time_utc",
        "partition": "venue",
    },
    "research.kr_rsi_5m": {
        "day": "(bucket_start AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": "symbol",
        "late": "late",
        "bar_time": "bucket_start",
        "partition": "venue",
        "gap_interval": "5 minutes",
        "where": "bucket_start >= (CAST(:start_day AS timestamp) AT TIME ZONE 'Asia/Seoul') AND bucket_start < (CAST(:end_day AS timestamp) AT TIME ZONE 'Asia/Seoul')",
    },
    "research.kr_candles_1m_toss": {
        "day": "session_date_kst",
        "symbol": "symbol",
        "late": "CASE WHEN batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%' THEN retrieved_at > time_utc + interval '1 minute' END",
        "bar_time": "time_utc",
        "partition": "session_segment",
    },
    "research.toss_investor_ranking_snapshots": {
        "day": "(ranked_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": None,
        "late": "CASE WHEN ranked_at IS NOT NULL AND first_received_at IS NOT NULL THEN first_received_at > ranked_at END",
    },
    "research.toss_investor_ranking_rows": {
        "day": "(s.ranked_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": "r.symbol",
        "late": None,
        "from": "research.toss_investor_ranking_rows r JOIN research.toss_investor_ranking_snapshots s ON s.id = r.snapshot_id",
    },
    "research.toss_sector_tree_versions": {
        "day": "(fetched_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": None,
        "late": None,
    },
    "research.toss_sectors": {
        "day": "(v.fetched_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": None,
        "late": None,
        "from": "research.toss_sectors s JOIN research.toss_sector_tree_versions v ON v.id = s.version_id",
    },
    "research.toss_sector_members": {
        "day": "(v.fetched_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": "m.symbol",
        "late": None,
        "from": "research.toss_sector_members m JOIN research.toss_sector_tree_versions v ON v.id = m.version_id",
    },
    "research.toss_sector_ranking_snapshots": {
        "day": "(first_received_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": None,
        "late": "CASE WHEN provider_time IS NOT NULL AND first_received_at IS NOT NULL THEN first_received_at > provider_time END",
    },
    "research.toss_sector_ranking_rows": {
        "day": "(s.first_received_at AT TIME ZONE 'Asia/Seoul')::date",
        "symbol": None,
        "late": None,
        "from": "research.toss_sector_ranking_rows r JOIN research.toss_sector_ranking_snapshots s ON s.id = r.snapshot_id",
    },
    "public.market_events": {
        "day": "event_date",
        "symbol": "symbol",
        "late": "CASE WHEN release_time_utc IS NOT NULL AND first_received_at IS NOT NULL THEN first_received_at > release_time_utc END",
    },
    "public.invest_screener_snapshots": {
        "day": "snapshot_date",
        "symbol": "symbol",
        "late": None,
    },
    "public.invest_crypto_screener_snapshots": {
        "day": "snapshot_date",
        "symbol": "symbol",
        "late": None,
    },
    "public.crypto_candles_1m": {
        "day": "(c.time AT TIME ZONE 'UTC')::date",
        "symbol": "ci.venue_symbol",
        "late": None,
        "from": "public.crypto_candles_1m c JOIN public.crypto_instruments ci ON ci.id = c.instrument_id",
        "where": "c.time >= (CAST(:start_day AS timestamp) AT TIME ZONE 'UTC') AND c.time < (CAST(:end_day AS timestamp) AT TIME ZONE 'UTC')",
    },
    "research.kr_auction_observations": {
        "day": "session_date",
        "symbol": "symbol",
        "late": "CASE WHEN provider_time_utc IS NOT NULL AND first_received_at IS NOT NULL THEN first_received_at > provider_time_utc END",
    },
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--as-of", type=date.fromisoformat, default=datetime.now(_KST).date()
    )
    return parser.parse_args(argv)


async def _read_collection(
    connection: Any, name: str, spec: dict[str, str | None], start: date, end: date
) -> list[dict[str, Any]]:
    day_expr = spec["day"]
    symbol_expr = spec["symbol"] or "NULL::text"
    relation = spec.get("from", name)
    late_expr = spec["late"]
    where_expr = spec.get(
        "where", f"{day_expr} >= :start_day AND {day_expr} < :end_day"
    )
    late_select = (
        ", count(*) FILTER (WHERE late_flag IS TRUE) AS late_rows, "
        "count(late_flag) AS late_eligible"
        if late_expr
        else ", NULL::bigint AS late_rows, NULL::bigint AS late_eligible"
    )
    late_column = (
        f", ({late_expr}) AS late_flag" if late_expr else ", NULL::boolean AS late_flag"
    )
    bar_time = spec.get("bar_time")
    bar_column = (
        f", {bar_time} AS bar_time" if bar_time else ", NULL::timestamptz AS bar_time"
    )
    partition = spec.get("partition", "")
    gap_interval = spec.get("gap_interval", "1 minute")
    partition_column = f", {partition} AS partition_key" if partition else ""
    lag_partition = (
        "PARTITION BY day, symbol, partition_key "
        if partition
        else "PARTITION BY day, symbol "
    )
    gap_cte = (
        f", gaps AS (SELECT day, count(*) FILTER (WHERE previous_bar IS NOT NULL AND bar_time > previous_bar + interval '{gap_interval}') AS gap_count, count(*) FILTER (WHERE previous_bar IS NOT NULL) AS transitions FROM (SELECT day, bar_time, lag(bar_time) OVER ("
        f"{lag_partition}ORDER BY bar_time) AS previous_bar FROM source_rows WHERE bar_time IS NOT NULL) AS ordered GROUP BY day)"
        if bar_time
        else ""
    )
    gap_select = (
        ", CASE WHEN gaps.transitions > 0 THEN gaps.gap_count::double precision / gaps.transitions ELSE NULL END AS gap_rate"
        if bar_time
        else ", NULL::double precision AS gap_rate"
    )
    gap_join = " LEFT JOIN gaps USING (day)" if bar_time else ""
    statement = text(
        f"WITH source_rows AS (SELECT {day_expr} AS day, {symbol_expr} AS symbol{partition_column}{late_column}{bar_column} "
        f"FROM {relation} WHERE {where_expr}), "
        f"daily AS (SELECT day, count(*) AS rows, count(DISTINCT symbol) AS distinct_symbols{late_select} FROM source_rows GROUP BY day)"
        f"{gap_cte} SELECT daily.day, daily.rows, daily.distinct_symbols, daily.late_rows, daily.late_eligible{gap_select} FROM daily{gap_join} ORDER BY daily.day"
    )
    results = await connection.execute(statement, {"start_day": start, "end_day": end})
    by_day = {row["day"]: row for row in results.mappings()}
    report = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        row = by_day.get(day)
        rows = int(row["rows"]) if row else 0
        late_rows = row["late_rows"] if row else None
        late_eligible = row["late_eligible"] if row else None
        report.append(
            {
                "date": day.isoformat(),
                "rows": rows,
                "distinct_symbols": int(row["distinct_symbols"]) if row else 0,
                "late_rate": (float(late_rows) / int(late_eligible))
                if late_rows is not None and late_eligible
                else None,
                "gap_rate": float(row["gap_rate"])
                if row and row["gap_rate"] is not None
                else None,
            }
        )
    return report


async def build_report(
    as_of: date, *, connection: Any | None = None, redis_client: Any | None = None
) -> dict[str, Any]:
    from app.services.collection_usage import (
        _get_redis_client,
        reader_counter_key,
        reader_last_hit_key,
    )

    start = as_of - timedelta(days=6)
    owns_connection = connection is None
    if connection is None:
        from app.core.db import engine

        conn = await engine.connect()
    else:
        conn = connection
    try:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '8s'"))
            tables = {}
            for name, spec in _COLLECTIONS.items():
                tables[name] = await _read_collection(
                    conn, name, spec, start, as_of + timedelta(days=1)
                )
        redis = redis_client
        if redis is None:
            try:
                redis = await _get_redis_client()
            except Exception:
                redis = None
        readers: dict[str, dict[str, Any]] = {}
        for name in _COLLECTIONS:
            short_name = name.split(".", 1)[1]
            daily: dict[str, int | None] = {}
            last_hit = None
            if redis is not None:
                try:
                    for offset in range(7):
                        day = (start + timedelta(days=offset)).isoformat()
                        value = await redis.get(reader_counter_key(short_name, day))
                        daily[day] = int(value) if value is not None else 0
                    last_hit = await redis.get(reader_last_hit_key(short_name))
                except Exception:
                    daily = {}
                    last_hit = None
            readers[name] = {"hits_by_day": daily, "last_hit": last_hit}
        return {
            "as_of": as_of.isoformat(),
            "window_start": start.isoformat(),
            "window_days": 7,
            "collections": {
                name: {"days": tables[name], "reader": readers[name]}
                for name in _COLLECTIONS
            },
        }
    finally:
        if owns_connection:
            await conn.close()


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="diagnose-collection-usage")
    try:
        print(
            json.dumps(
                await build_report(args.as_of),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
        return 0
    except Exception as exc:
        logger.error("collection usage diagnostic failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

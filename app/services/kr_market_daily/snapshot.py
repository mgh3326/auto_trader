"""On-demand Naver KR market snapshots and rankings."""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal
from app.services.kr_market_daily.client import (
    KST,
    PAGE_SIZE,
    NaverMarketDailyError,
    _Client,
    _decimal,
    _items,
)
from app.services.market_events.session_calendar import previous_trading_session

SOURCE = "naver_market_value"
MARKETS = ("KOSPI", "KOSDAQ")
_REUSE_WINDOW = timedelta(seconds=60)
_MAX_MARKET_PAGES = 40
_MARKET_TIMEOUT_SECONDS = 60

_LATEST = text("""
    SELECT *, clock_timestamp() AS read_at
    FROM public.kr_market_snapshots
    ORDER BY published_at DESC, snapshot_id DESC LIMIT 1
""")
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended('kr_market_snapshot', 0))")
_PUBLISH = text("""
    INSERT INTO public.kr_market_snapshots
        (snapshot_id, first_received_at, market_status)
    VALUES (:snapshot_id, :first_received_at, CAST(:market_status AS jsonb))
    RETURNING *
""")
_INSERT_ROWS = text("""
    INSERT INTO public.kr_market_snapshot_rows
        (snapshot_id, market, symbol, name, stock_end_type, price, price_change, change_rate_pct,
         accumulated_volume, accumulated_trading_value_krw, market_cap_krw,
         provider_time, first_received_at, previous_volume)
    VALUES (:snapshot_id, :market, :symbol, :name, :stock_end_type, :price, :price_change,
            :change_rate_pct, :accumulated_volume, :accumulated_trading_value_krw,
            :market_cap_krw, :provider_time, :first_received_at, :previous_volume)
""")
_READ_ROWS = text("""
    SELECT * FROM public.kr_market_snapshot_rows WHERE snapshot_id = :snapshot_id
""")
_ROWS_SUMMARY = text("""
    SELECT count(*) AS total_count, min(provider_time) AS provider_time_min,
           max(provider_time) AS provider_time_max
    FROM public.kr_market_snapshot_rows WHERE snapshot_id = :snapshot_id
""")
_PREVIOUS_VOLUMES = text("""
    SELECT DISTINCT ON (c.symbol) c.symbol, c.volume
    FROM public.kr_candles_1d AS c
    WHERE c.venue = 'KRX' AND c.symbol = ANY(CAST(:symbols AS text[]))
      AND c.time >= :start AND c.time < :end
      AND (
        EXISTS (
            SELECT 1 FROM public.krx_official_daily AS o
            WHERE o.symbol = c.symbol AND o.session_date = :day
              AND o.first_received_at >= :end AND o.volume = c.volume
        ) OR EXISTS (
            SELECT 1 FROM public.kr_candles_1d_revisions AS r
            WHERE r.symbol = c.symbol AND r.time = c.time AND r.venue = c.venue
              AND r.kind = 'confirmation' AND r.new_volume = c.volume
              AND r.new_source = c.source
        )
      )
    ORDER BY c.symbol, c.time DESC
""")
_local_lock = asyncio.Lock()


def _row(data: Mapping[str, Any], market: str, received: datetime) -> dict[str, Any]:
    symbol = data["itemCode"]
    if not isinstance(symbol, str) or not re.fullmatch(r"[0-9A-Z]{6}", symbol):
        raise ValueError("invalid KR code")
    name, end_type = data["stockName"], data["stockEndType"]
    if not all(
        isinstance(value, str) and value.strip() and "\x00" not in value
        for value in (name, end_type)
    ):
        raise ValueError("missing stock identity")
    stamp = datetime.fromisoformat(data["localTradedAt"])
    if stamp.tzinfo is None:
        raise ValueError("provider timestamp must include offset")
    return {
        "symbol": symbol,
        "market": market,
        "name": name,
        "stock_end_type": end_type,
        "provider_time": stamp,
        "first_received_at": received,
        "price": _decimal(data["closePriceRaw"], field="closePriceRaw"),
        "price_change": _decimal(
            data["compareToPreviousClosePriceRaw"],
            field="compareToPreviousClosePriceRaw",
        ),
        "change_rate_pct": _decimal(
            data["fluctuationsRatio"], field="fluctuationsRatio"
        ),
        "accumulated_volume": _decimal(
            data["accumulatedTradingVolumeRaw"], field="accumulatedTradingVolumeRaw"
        ),
        "accumulated_trading_value_krw": _decimal(
            data["accumulatedTradingValueRaw"], field="accumulatedTradingValueRaw"
        ),
        "market_cap_krw": _decimal(data["marketValueRaw"], field="marketValueRaw"),
    }


async def _fetch_market(
    client: _Client, market: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    url = f"https://m.stock.naver.com/api/stocks/marketValue/{market}"
    rows: dict[str, dict[str, Any]] = {}
    total: int | None = None
    reason = None
    try:
        async with asyncio.timeout(_MARKET_TIMEOUT_SECONDS):
            for page in range(1, _MAX_MARKET_PAGES + 1):
                payload = await client.get_json(
                    url,
                    {"page": str(page), "pageSize": str(PAGE_SIZE)},
                    NaverMarketDailyError,
                )
                received = datetime.now(UTC)
                if not isinstance(payload, Mapping):
                    raise ValueError("invalid page")
                page_total = payload.get("totalCount")
                if type(page_total) is not int or page_total <= 0:
                    raise ValueError("invalid totalCount")
                if total is None:
                    total = page_total
                page_rows = _items(payload, "stocks")
                if (
                    page_total != total
                    or not page_rows
                    or len(rows) + len(page_rows) > total
                ):
                    raise ValueError("inconsistent page")
                parsed = [_row(item, market, received) for item in page_rows]
                symbols = {row["symbol"] for row in parsed}
                if len(symbols) != len(parsed) or symbols.intersection(rows):
                    raise ValueError("duplicate symbol")
                rows.update((row["symbol"], row) for row in parsed)
                if len(rows) == total:
                    break
            else:
                reason = "provider_budget_exhausted"
    except TimeoutError:
        reason = "provider_budget_exhausted"
    except NaverMarketDailyError:
        reason = "provider_request_failed"
    except (ValueError, KeyError, TypeError):
        reason = "invalid_provider_page"
    return list(rows.values()), {
        "status": ("complete" if reason is None else "partial" if rows else "failed"),
        "reason": reason,
        "row_count": len(rows),
        "provider_total_count": total,
    }


async def _attach_previous_volumes(
    db: AsyncSession, rows: list[dict[str, Any]]
) -> None:
    by_session: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        row["previous_volume"] = None
        by_session[row["provider_time"].astimezone(KST).date()].append(row)

    for session, session_rows in by_session.items():
        day = previous_trading_session("kr", session)
        if day is None:
            continue
        start = datetime.combine(day, time.min, KST)
        result = await db.execute(
            _PREVIOUS_VOLUMES,
            {
                "day": day,
                "start": start,
                "end": start + timedelta(days=1),
                "symbols": [row["symbol"] for row in session_rows],
            },
        )
        volumes = {row.symbol: row.volume for row in result}
        for row in session_rows:
            row["previous_volume"] = volumes.get(row["symbol"])


async def _publish(db: AsyncSession) -> Mapping[str, Any]:
    client = _Client()
    rows = []
    markets = {}
    for market in MARKETS:
        market_rows, markets[market] = await _fetch_market(client, market)
        rows.extend(market_rows)
    await _attach_previous_volumes(db, rows)
    snapshot_id = uuid4()
    result = await db.execute(
        _PUBLISH,
        {
            "snapshot_id": snapshot_id,
            "first_received_at": min(
                (row["first_received_at"] for row in rows), default=None
            ),
            "market_status": json.dumps(markets),
        },
    )
    header = result.mappings().one()
    if rows:
        await db.execute(
            _INSERT_ROWS, [dict(row, snapshot_id=snapshot_id) for row in rows]
        )
    return header


def _rank(
    header: Mapping[str, Any], rows: list[Mapping[str, Any]], limit: int
) -> dict[str, Any]:
    breadth = dict.fromkeys(("advancers", "decliners", "unchanged"), 0)
    items = []
    for row in rows:
        previous = row["previous_volume"]
        change = row["price_change"]
        direction = (
            "advancers" if change > 0 else "decliners" if change < 0 else "unchanged"
        )
        breadth[direction] += 1
        item = {key: value for key, value in row.items() if key != "snapshot_id"}
        item["volume_surge"] = (
            row["accumulated_volume"] / previous if previous and previous > 0 else None
        )
        item["volume_surge_reason"] = (
            "previous_volume_missing"
            if previous is None
            else "previous_volume_nonpositive"
            if previous <= 0
            else None
        )
        items.append(item)

    def ranking(
        candidates: list[dict[str, Any]], field: str, *, ascending: bool = False
    ) -> list[dict[str, Any]]:
        ordered = sorted(
            candidates,
            key=lambda row: (
                row[field] is None,
                (row[field] if ascending else -row[field])
                if row[field] is not None
                else 0,
                row["market"],
                row["symbol"],
            ),
        )
        # The default FastAPI Decimal encoder converts to floats.
        return [
            {
                key: format(value, "f") if isinstance(value, Decimal) else value
                for key, value in row.items()
            }
            for row in ordered[:limit]
        ]

    times = [row["provider_time"] for row in rows]
    return {
        "snapshot_id": header["snapshot_id"],
        "first_received_at": header["first_received_at"],
        "published_at": header["published_at"],
        "provider_time_min": min(times, default=None),
        "provider_time_max": max(times, default=None),
        "source": SOURCE,
        "row_count": len(rows),
        "market_status": header["market_status"],
        "breadth": breadth if rows else None,
        "top_gainers": ranking(
            [row for row in items if row["price_change"] > 0], "change_rate_pct"
        ),
        "top_losers": ranking(
            [row for row in items if row["price_change"] < 0],
            "change_rate_pct",
            ascending=True,
        ),
        "top_trading_value": ranking(items, "accumulated_trading_value_krw"),
        "volume_surge": ranking(items, "volume_surge"),
    }


async def _stored_or_fetch(*, fetch: bool, limit: int) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db, db.begin():
        if fetch:
            # Serialize stale reads across API processes, then recheck freshness.
            await db.execute(_LOCK)
        header = (await db.execute(_LATEST)).mappings().first()
        if fetch and (
            header is None
            or header["read_at"] - header["published_at"] >= _REUSE_WINDOW
        ):
            header = await _publish(db)
        if header is None:
            return None
        result = await db.execute(_READ_ROWS, {"snapshot_id": header["snapshot_id"]})
        return _rank(header, list(result.mappings()), limit)


async def get_snapshot(*, stored_only: bool, limit: int) -> dict[str, Any] | None:
    if stored_only:
        return await _stored_or_fetch(fetch=False, limit=limit)
    # Queued requests in this process do not occupy database connections.
    async with _local_lock:
        return await _stored_or_fetch(fetch=True, limit=limit)


_ROW_SORT_COLUMNS = {
    "change_rate": "change_rate_pct",
    "traded_value": "accumulated_trading_value_krw",
    "market_cap": "market_cap_krw",
    "volume": "accumulated_volume",
}


async def _stored_or_fetch_rows(
    *, fetch: bool, limit: int, offset: int, sort: str, direction: str
) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db, db.begin():
        if fetch:
            await db.execute(_LOCK)
        header = (await db.execute(_LATEST)).mappings().first()
        if fetch and (
            header is None
            or header["read_at"] - header["published_at"] >= _REUSE_WINDOW
        ):
            header = await _publish(db)
        if header is None:
            return None

        summary = (
            (await db.execute(_ROWS_SUMMARY, {"snapshot_id": header["snapshot_id"]}))
            .mappings()
            .one()
        )
        column = _ROW_SORT_COLUMNS[sort]
        order = "ASC" if direction == "asc" else "DESC"
        page_query = text(f"""
            SELECT * FROM public.kr_market_snapshot_rows
            WHERE snapshot_id = :snapshot_id
            ORDER BY {column} {order}, market ASC, symbol ASC
            LIMIT :limit OFFSET :offset
        """)
        page = await db.execute(
            page_query,
            {"snapshot_id": header["snapshot_id"], "limit": limit, "offset": offset},
        )
        rows = []
        for row in page.mappings():
            rows.append(
                {
                    key: format(value, "f") if isinstance(value, Decimal) else value
                    for key, value in row.items()
                    if key != "snapshot_id"
                }
            )
        return {
            "snapshot_id": header["snapshot_id"],
            "source": SOURCE,
            "total_count": summary["total_count"],
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "dir": direction,
            "first_received_at": header["first_received_at"],
            "published_at": header["published_at"],
            "provider_time_min": summary["provider_time_min"],
            "provider_time_max": summary["provider_time_max"],
            "rows": rows,
        }


async def get_snapshot_rows(
    *, stored_only: bool, limit: int, offset: int, sort: str, direction: str
) -> dict[str, Any] | None:
    if stored_only:
        return await _stored_or_fetch_rows(
            fetch=False,
            limit=limit,
            offset=offset,
            sort=sort,
            direction=direction,
        )
    async with _local_lock:
        return await _stored_or_fetch_rows(
            fetch=True,
            limit=limit,
            offset=offset,
            sort=sort,
            direction=direction,
        )

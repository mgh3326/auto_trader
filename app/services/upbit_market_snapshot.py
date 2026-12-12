"""On-demand, append-only Upbit KRW whole-market ticker snapshots."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import text

from app.core.db import AsyncSessionLocal

BASE = "https://api.upbit.com/v1"
REUSE = timedelta(seconds=60)
REFRESH_TIMEOUT_SECONDS = 60
_CROSS_PROCESS_LOCK_TIMEOUT = "5s"
_local_lock = asyncio.Lock()


def _decimal(value: object, field: str) -> Decimal:
    if type(value) not in (str, int):
        raise ValueError(f"{field} must be decimal text")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} invalid") from exc
    if not result.is_finite():
        raise ValueError(f"{field} invalid")
    return result


async def _json(
    client: httpx.AsyncClient, path: str, params: dict[str, str] | None = None
) -> Any:
    url = f"{BASE}/{path}"
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.upbit.com"
        or parsed.path not in {"/v1/market/all", "/v1/ticker"}
    ):
        raise ValueError("Upbit host/path rejected")
    response = await client.get(url, params=params)
    response.raise_for_status()
    return json.loads(response.content, parse_float=str, parse_int=str)


async def _fetch() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    timeout = httpx.Timeout(15)
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, headers={"Accept": "application/json"}
    ) as client:
        markets_raw = await _json(client, "market/all", {"isDetails": "true"})
        if not isinstance(markets_raw, list):
            raise ValueError("invalid market list")
        market_info = {
            row["market"]: row
            for row in markets_raw
            if isinstance(row, dict)
            and isinstance(row.get("market"), str)
            and row["market"].startswith("KRW-")
        }
        markets = sorted(market_info)
        if not markets:
            raise ValueError("empty KRW market list")
        rows: list[dict[str, Any]] = []
        for offset in range(0, len(markets), 100):
            batch = markets[offset : offset + 100]
            payload = await _json(client, "ticker", {"markets": ",".join(batch)})
            received = datetime.now(UTC)
            if not isinstance(payload, list) or len(payload) != len(batch):
                raise ValueError("incomplete ticker batch")
            for item in payload:
                if not isinstance(item, dict) or item.get("market") not in batch:
                    raise ValueError("unexpected ticker")
                stamp = item.get("trade_timestamp")
                if type(stamp) is not str and type(stamp) is not int:
                    raise ValueError("invalid provider timestamp")
                millis = int(stamp)
                rows.append(
                    {
                        "market": item["market"],
                        "korean_name": market_info[item["market"]].get(
                            "korean_name", ""
                        ),
                        "english_name": market_info[item["market"]].get(
                            "english_name", ""
                        ),
                        "trade_price": _decimal(item.get("trade_price"), "trade_price"),
                        "signed_change_rate": _decimal(
                            item.get("signed_change_rate"), "signed_change_rate"
                        ),
                        "acc_trade_price_24h": _decimal(
                            item.get("acc_trade_price_24h"), "acc_trade_price_24h"
                        ),
                        "acc_trade_volume_24h": _decimal(
                            item.get("acc_trade_volume_24h"), "acc_trade_volume_24h"
                        ),
                        "provider_time": datetime.fromtimestamp(millis / 1000, UTC),
                        "first_received_at": received,
                    }
                )
        return rows, {
            "status": "complete",
            "row_count": len(rows),
            "market_count": len(markets),
        }


async def _latest(db):
    result = await db.execute(
        text(
            "SELECT * FROM public.upbit_market_snapshots ORDER BY published_at DESC, snapshot_id DESC LIMIT 1"
        )
    )
    return result.mappings().one_or_none()


async def _get_snapshot(
    *,
    stored_only: bool = False,
    view: str = "rankings",
    limit: int = 20,
    offset: int = 0,
    sort: str = "change_rate",
    direction: str = "desc",
) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db:
        header = await _latest(db)
        if stored_only and header is None:
            return None
        if header is None or (
            datetime.now(UTC) - header["published_at"] >= REUSE and not stored_only
        ):
            await db.execute(
                text(f"SET LOCAL lock_timeout = '{_CROSS_PROCESS_LOCK_TIMEOUT}'")
            )
            await db.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended('upbit_market_snapshot', 0))"
                )
            )
            header = await _latest(db)
            if header is None or datetime.now(UTC) - header["published_at"] >= REUSE:
                rows, status = await _fetch()
                snapshot_id = uuid4()
                await db.execute(
                    text(
                        "INSERT INTO public.upbit_market_snapshots(snapshot_id, first_received_at, market_status) VALUES (:id,:received,CAST(:status AS jsonb))"
                    ),
                    {
                        "id": snapshot_id,
                        "received": min(
                            (r["first_received_at"] for r in rows), default=None
                        ),
                        "status": json.dumps(status),
                    },
                )
                if rows:
                    await db.execute(
                        text(
                            """INSERT INTO public.upbit_market_snapshot_rows(snapshot_id, market,korean_name,english_name,trade_price,signed_change_rate,acc_trade_price_24h,acc_trade_volume_24h,provider_time,first_received_at) VALUES (:snapshot_id,:market,:korean_name,:english_name,:trade_price,:signed_change_rate,:acc_trade_price_24h,:acc_trade_volume_24h,:provider_time,:first_received_at)"""
                        ),
                        [dict(row, snapshot_id=snapshot_id) for row in rows],
                    )
                await db.commit()
                header = await _latest(db)
        if header is None:
            return None
        allowed = {
            "change_rate": "signed_change_rate",
            "traded_value": "acc_trade_price_24h",
        }
        if sort not in allowed:
            raise ValueError("invalid sort")
        order = "ASC" if direction == "asc" else "DESC"
        if view == "rows":
            result = await db.execute(
                text(
                    f"SELECT * FROM public.upbit_market_snapshot_rows WHERE snapshot_id=:id ORDER BY {allowed[sort]} {order}, market ASC LIMIT :limit OFFSET :offset"
                ),
                {"id": header["snapshot_id"], "limit": limit, "offset": offset},
            )
            total = await db.execute(
                text(
                    "SELECT count(*) FROM public.upbit_market_snapshot_rows WHERE snapshot_id=:id"
                ),
                {"id": header["snapshot_id"]},
            )
            all_rows = [_api_row(dict(r)) for r in result.mappings()]
            bounds = await db.execute(
                text(
                    "SELECT min(provider_time), max(provider_time) FROM public.upbit_market_snapshot_rows WHERE snapshot_id=:id"
                ),
                {"id": header["snapshot_id"]},
            )
            time_min, time_max = bounds.one()
            return {
                "snapshot_id": str(header["snapshot_id"]),
                "first_received_at": header["first_received_at"],
                "published_at": header["published_at"],
                "provider_time_min": time_min,
                "provider_time_max": time_max,
                "total_count": total.scalar_one(),
                "limit": limit,
                "offset": offset,
                "rows": all_rows,
            }
        result = await db.execute(
            text(
                "SELECT * FROM public.upbit_market_snapshot_rows WHERE snapshot_id=:id ORDER BY signed_change_rate DESC, market"
            ),
            {"id": header["snapshot_id"]},
        )
        rows = [dict(r) for r in result.mappings()]
        return {
            "snapshot_id": str(header["snapshot_id"]),
            "first_received_at": header["first_received_at"],
            "published_at": header["published_at"],
            "rankings": {
                "gainers": [_api_row(r) for r in rows[:limit]],
                "losers": [
                    _api_row(r)
                    for r in sorted(
                        rows, key=lambda r: (r["signed_change_rate"], r["market"])
                    )[:limit]
                ],
                "traded_value": [
                    _api_row(r)
                    for r in sorted(
                        rows, key=lambda r: (-r["acc_trade_price_24h"], r["market"])
                    )[:limit]
                ],
            },
        }


async def get_snapshot(
    *,
    stored_only: bool = False,
    view: str = "rankings",
    limit: int = 20,
    offset: int = 0,
    sort: str = "change_rate",
    direction: str = "desc",
) -> dict[str, Any] | None:
    arguments = {
        "stored_only": stored_only,
        "view": view,
        "limit": limit,
        "offset": offset,
        "sort": sort,
        "direction": direction,
    }
    if stored_only:
        return await _get_snapshot(**arguments)
    async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS):
        async with _local_lock:
            return await _get_snapshot(**arguments)


def _api_row(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    for key in (
        "trade_price",
        "signed_change_rate",
        "acc_trade_price_24h",
        "acc_trade_volume_24h",
    ):
        row[key] = str(row[key])
    return row

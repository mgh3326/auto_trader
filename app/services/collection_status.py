"""Read-only health projection of the checked-in collector inventory."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.core.db import AsyncSessionLocal
from app.services.collection_usage import (
    collection_usage_get,
    kind_last_hit_key,
    minute_request_stats_key,
)

ConsumerKind = Literal["board", "mcp", "strategy", "trigger", "retro", "backtest"]
_REGISTRY = Path(__file__).resolve().parents[2] / "config/collection_registry.yaml"


class Consumer(BaseModel):
    kind: ConsumerKind
    evidence_path: str


class Table(BaseModel, frozen=True):
    name: str = Field(pattern=r"^(public|research|review)\.[a-z][a-z0-9_]*$")
    timestamp: (
        Literal[
            "first_received_at",
            "ingested_at",
            "created_at",
            "retrieved_at",
            "recorded_at",
            "decided_at",
        ]
        | None
    )


class OutputLocation(BaseModel):
    tables: list[str]
    files: list[str]
    reason: str | None


class DailyWriteVolume(BaseModel):
    value: int | None = Field(ge=0)
    unit: Literal["rows/day", "bytes/day"] | None
    reason: str | None


class Retention(BaseModel):
    days: int | None = Field(gt=0)
    reason: str | None


class Collector(BaseModel):
    job: str
    run_host: Literal["pi", "desktop", "m1", "oci"]
    relocation: Literal["pi", "desktop", "go", "retired"]
    relocation_evidence: str | None
    output_location: OutputLocation
    canonical: Literal["db", "file"] | None
    daily_write_volume: DailyWriteVolume
    retention: Retention
    db_reflected: Literal["yes", "no", "n/a"]
    read_verified: Literal["board", "mcp", "strategy", "unverified"]
    inventory_line: int | None
    cadence: list[str]
    fresh_for_minutes: int | None = Field(gt=0)
    verdict: Literal["KEEP", "ON-DEMAND", "RETIRE-candidate"]
    outputs: str
    tables: list[Table]
    consumers: list[Consumer]
    usage_keys: dict[ConsumerKind, list[str]] = Field(default_factory=dict)
    request_market: Literal["kr", "us"] | None = None


class Registry(BaseModel):
    collectors: list[Collector]


@cache
def load_registry() -> Registry:
    return Registry.model_validate(
        yaml.safe_load(_REGISTRY.read_text(encoding="utf-8"))
    )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _table_metrics(table: Table, now: datetime):
    if table.timestamp is None:
        return None, "receipt_clock_unavailable"
    # Identifiers are validated at registry load and cannot come from requests.
    column = table.timestamp
    try:
        async with asyncio.timeout(2), AsyncSessionLocal() as db:
            await db.execute(
                text(
                    "SELECT set_config('statement_timeout', '1000ms', true), set_config('TimeZone', 'UTC', true)"
                )
            )
            row = (
                await db.execute(
                    text(f"""
                        SELECT
                            (SELECT {column} FROM {table.name}
                             WHERE {column} <= CAST(:now AS timestamptz)
                             ORDER BY {column} DESC LIMIT 1) AS latest,
                            count(*) FILTER (WHERE {column} >= CAST(:day AS timestamptz)) AS rows_1d,
                            count(*) AS rows_7d
                        FROM {table.name}
                        WHERE {column} BETWEEN CAST(:week AS timestamptz) AND CAST(:now AS timestamptz)
                    """),
                    {
                        "now": now,
                        "day": now - timedelta(days=1),
                        "week": now - timedelta(days=7),
                    },
                )
            ).one()
        return row, None
    except Exception:
        return None, "table_read_unavailable"


def _table_status(table: Table, metrics, now: datetime, minutes: int | None) -> dict:
    row, reason = metrics
    latest = _utc(row.latest) if row and row.latest is not None else None
    if reason:
        freshness = "unverified"
    elif latest is None:
        freshness = "missing"
    elif minutes is None:
        freshness, reason = "unverified", "cadence_unverified"
    elif latest >= now - timedelta(minutes=minutes):
        freshness = "fresh"
    else:
        freshness = "late"
    return {
        **table.model_dump(),
        "scope": "table",
        "freshness": freshness,
        "reason": reason,
        "latest_at": latest,
        "rows_1d": row.rows_1d if row else None,
        "rows_7d": row.rows_7d if row else None,
    }


def _daily_write_volume(collector: Collector, table_metrics: list) -> dict:
    if collector.canonical != "db":
        return collector.daily_write_volume.model_dump()
    rows = [row.rows_1d for row, _ in table_metrics if row is not None]
    complete = bool(rows) and len(rows) == len(table_metrics)
    return {
        "value": sum(rows) if complete else None,
        "unit": "rows/day",
        "reason": None if complete else "table_volume_unverified",
    }


async def _last_use(keys: list[str]) -> dict:
    latest = None
    reason = "consumer_not_instrumented" if not keys else "marker_missing"
    for key in keys:
        try:
            raw = await collection_usage_get(key)
            if raw is not None:
                value = datetime.fromisoformat(raw)
                if value.tzinfo is None:
                    raise ValueError("missing timezone")
                latest = max(latest, value) if latest is not None else value
        except Exception:
            reason = "marker_read_unavailable"
    return {
        "state": "observed" if latest is not None else "unverified",
        "last_used_at": latest,
        "reason": None if latest is not None else reason,
    }


class RequestStats(BaseModel):
    count: int = Field(ge=0)
    filled: int = Field(ge=0)
    failed: int = Field(ge=0)
    latency: dict[int, int]


def _percentile(histogram: dict[int, int], percent: int) -> int | None:
    total = sum(histogram.values())
    if not total:
        return None
    rank = (total * percent + 99) // 100
    for upper_ms, count in sorted(histogram.items()):
        rank -= count
        if rank <= 0:
            return upper_ms
    return None


async def _request_stats(market: str, now: datetime) -> dict:
    day = now.date().isoformat()
    result = {
        "window": "utc_day",
        "date": day,
        "count": None,
        "filled": None,
        "failed": None,
        "p50_latency_ms": None,
        "p95_latency_ms": None,
    }
    try:
        raw = await collection_usage_get(minute_request_stats_key(market, day))
        if raw is None:
            return {**result, "reason": "request_observation_missing"}
        stats = RequestStats.model_validate_json(raw)
        if any(ms < 0 or n < 0 for ms, n in stats.latency.items()):
            raise ValueError("invalid request histogram")
        return {
            **result,
            **stats.model_dump(exclude={"latency"}),
            "p50_latency_ms": _percentile(stats.latency, 50),
            "p95_latency_ms": _percentile(stats.latency, 95),
            "reason": None,
        }
    except Exception:
        return {**result, "reason": "request_stats_unavailable"}


async def collection_status(now: datetime) -> dict:
    collectors = load_registry().collectors
    tables = dict.fromkeys(
        table for collector in collectors for table in collector.tables
    )
    markers = {
        (kind, tuple(keys))
        for collector in collectors
        for kind, keys in collector.usage_keys.items()
    }
    markets = {c.request_market for c in collectors if c.request_market is not None}
    # Bound concurrency across all parts while deduplicating shared tables and keys.
    slots = asyncio.Semaphore(6)

    async def bounded(call, *args):
        async with slots:
            return await call(*args)

    async with asyncio.TaskGroup() as group:
        table_reads = {
            table: group.create_task(bounded(_table_metrics, table, now))
            for table in tables
        }
        usage_reads = {
            (kind, keys): group.create_task(
                bounded(_last_use, [kind_last_hit_key(kind, key) for key in keys])
            )
            for kind, keys in markers
        }
        request_reads = {
            market: group.create_task(bounded(_request_stats, market, now))
            for market in markets
        }
    unverified = await _last_use([])
    return {
        "as_of": now,
        "collectors": [
            {
                **collector.model_dump(
                    exclude={"tables", "usage_keys", "request_market"}
                ),
                "host": collector.run_host,
                "daily_write_volume": _daily_write_volume(
                    collector,
                    [table_reads[table].result() for table in collector.tables],
                ),
                "tables": [
                    _table_status(
                        table,
                        table_reads[table].result(),
                        now,
                        collector.fresh_for_minutes,
                    )
                    for table in collector.tables
                ],
                "last_use": {
                    kind: usage_reads[
                        (kind, tuple(collector.usage_keys[kind]))
                    ].result()
                    if kind in collector.usage_keys
                    else unverified
                    for kind in dict.fromkeys(
                        consumer.kind for consumer in collector.consumers
                    )
                },
                "on_demand": request_reads[collector.request_market].result()
                if collector.request_market
                else None,
                "run_count": None,
                "run_count_reason": "scheduler_not_observed",
            }
            for collector in collectors
        ],
    }

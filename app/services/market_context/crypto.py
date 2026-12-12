"""Crypto parts of the market-context reader: Binance USD-M funding and open interest.

Both are stored in ``crypto_insight_snapshots`` through the existing repository (insert-only
because the rows carry a timing record) and fetched through the existing public GET
collectors (fixed host, no redirects, no key).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import sqlalchemy as sa

from app.core.db import AsyncSessionLocal
from app.models.crypto_insight_snapshot import CryptoInsightSnapshot
from app.services.crypto_insight_snapshots.availability import timing_of
from app.services.crypto_insight_snapshots.repository import (
    CryptoInsightSnapshotsRepository,
    CryptoInsightSnapshotUpsert,
    redact_sensitive_payload,
)
from app.services.external.crypto_insights import (
    FUNDING_SETTLEMENT_METRIC,
    FUNDING_SETTLEMENT_PROVIDER,
    OPEN_INTEREST_METRIC,
    OPEN_INTEREST_PROVIDER,
    CryptoInsightProviderResult,
    fetch_binance_open_interest,
    fetch_binance_settlement_funding_prints,
)
from app.services.market_context.engine import (
    Observation,
    PartSpec,
    ProviderFetchError,
)

# A print is "current" while it is no older than one settlement period plus a margin
# (Binance settles every 1, 2, 4 or 8 hours).
FUNDING_MAX_AGE = dt.timedelta(hours=9)
# Open interest is a point value; the 5m history bar is the finest the provider keeps.
OPEN_INTEREST_MAX_AGE = dt.timedelta(minutes=15)
_READ_LIMIT = 24
_BASE = re.compile(r"[A-Z0-9]{2,15}")


def usdm_symbol(symbol: str) -> str | None:
    """``BTC``, ``BTCUSDT`` and ``KRW-BTC`` all mean the USD-M pair ``BTCUSDT``."""
    text = symbol.strip().upper()
    if text.startswith("KRW-"):
        text = text[4:]
    if text.endswith("USDT") and len(text) > 4:
        text = text[:-4]
    if _BASE.fullmatch(text) is None:
        return None
    return f"{text}USDT"


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f")


async def _read_insight_rows(
    metric: str, provider: str, symbol: str, as_of: dt.datetime
) -> list[Observation]:
    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    sa.select(CryptoInsightSnapshot)
                    .where(
                        CryptoInsightSnapshot.metric == metric,
                        CryptoInsightSnapshot.provider == provider,
                        CryptoInsightSnapshot.symbol == symbol,
                        CryptoInsightSnapshot.snapshot_at <= as_of,
                    )
                    .order_by(
                        CryptoInsightSnapshot.snapshot_at.desc(),
                        CryptoInsightSnapshot.id.desc(),
                    )
                    .limit(_READ_LIMIT)
                )
            )
            .scalars()
            .all()
        )
    out: list[Observation] = []
    for row in rows:
        timing = timing_of(row.raw_payload)
        if timing is None or row.value is None:
            continue  # no readable timing: unknown, not available
        raw = row.raw_payload or {}
        data: dict[str, Any] = {"symbol": symbol, "unit": row.unit}
        if metric == FUNDING_SETTLEMENT_METRIC:
            data["funding_rate"] = _plain(row.value)
            data["settlement_period_seconds"] = raw.get("settlement_period_seconds")
        else:
            data["open_interest"] = _plain(row.value)
            data["notional_usd"] = raw.get("notional_usd")
            data["endpoint"] = raw.get("endpoint")
        out.append(
            Observation(
                event_time=timing.event_at,
                known_at=timing.first_available_at,
                data=data,
            )
        )
    return out


async def _store(result: CryptoInsightProviderResult) -> None:
    if not result.metrics:
        if result.warnings:
            # Warning text can quote provider output; only its presence is reported.
            raise ProviderFetchError()
        return
    payloads = [
        CryptoInsightSnapshotUpsert(
            metric=m.metric,
            provider=m.provider,
            symbol=m.symbol,
            value=m.value,
            unit=m.unit,
            label=m.label,
            snapshot_at=m.observed_at.astimezone(dt.UTC).replace(microsecond=0),
            source_url=m.source_url,
            freshness_seconds=m.freshness_seconds,
            raw_payload=redact_sensitive_payload(m.raw_payload),
        )
        for m in result.metrics
    ]
    async with AsyncSessionLocal.begin() as db:
        await CryptoInsightSnapshotsRepository(db).upsert(payloads)


def _http_client(
    on_send: Callable[[], None], transport: httpx.AsyncBaseTransport | None
) -> httpx.AsyncClient:
    async def count(_request: httpx.Request) -> None:
        on_send()

    return httpx.AsyncClient(
        timeout=10.0,
        follow_redirects=False,
        transport=transport,
        event_hooks={"request": [count]},
    )


def _fresh(max_age: dt.timedelta):
    def is_fresh(items: Sequence[Observation], as_of: dt.datetime) -> bool:
        return max(o.event_time for o in items) >= as_of - max_age

    return is_fresh


def funding_spec(
    pair: str, *, live: bool, transport: httpx.AsyncBaseTransport | None = None
) -> PartSpec:
    async def read(as_of: dt.datetime) -> list[Observation]:
        return await _read_insight_rows(
            FUNDING_SETTLEMENT_METRIC, FUNDING_SETTLEMENT_PROVIDER, pair, as_of
        )

    async def fetch(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
        async with _http_client(on_send, transport) as http:
            result = await fetch_binance_settlement_funding_prints(
                http, symbol=pair, end_time=None if live else as_of
            )
        await _store(result)

    return PartSpec(
        name="funding_rate",
        source="binance_usdm_funding_history",
        provider="binance_usdm",
        fetch_cost=1,
        read=read,
        fetch=fetch,
        is_fresh=_fresh(FUNDING_MAX_AGE),
        max_items=3,
    )


def open_interest_spec(
    pair: str, *, live: bool, transport: httpx.AsyncBaseTransport | None = None
) -> PartSpec:
    async def read(as_of: dt.datetime) -> list[Observation]:
        return await _read_insight_rows(
            OPEN_INTEREST_METRIC, OPEN_INTEREST_PROVIDER, pair, as_of
        )

    async def fetch(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
        async with _http_client(on_send, transport) as http:
            result = await fetch_binance_open_interest(
                http, symbol=pair, as_of=None if live else as_of
            )
        await _store(result)

    return PartSpec(
        name="open_interest",
        source="binance_usdm_open_interest",
        provider="binance_usdm",
        fetch_cost=1,
        read=read,
        fetch=fetch,
        is_fresh=_fresh(OPEN_INTEREST_MAX_AGE),
        max_items=3,
    )

"""Point-in-time research observations and the sole database writer."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text

Kind = Literal[
    "orderbook",
    "trade",
    "candle_1m",
    "virtual_asset_warning",
    "market_warning",
    "accounts",
    "wallet_status",
    "orders_chance",
    "myOrder",
    "myAsset",
]
PRIVATE_KINDS = frozenset(
    {"accounts", "wallet_status", "orders_chance", "myOrder", "myAsset"}
)


@dataclass(frozen=True, slots=True)
class Observation:
    kind: Kind
    market: str | None
    provider_time: datetime | None
    first_received_at: datetime
    payload: dict[str, Any] | list[dict[str, Any]]
    # Only set when the provider offers enough identity for repeat-read deduplication.
    identity: str | None = None


def milliseconds(value: int | str) -> datetime:
    if type(value) not in (int, str):
        raise ValueError("expected provider epoch milliseconds")
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(value))


def exact_json(payload: Any) -> str:
    def encode(value: object) -> str:
        if isinstance(value, Decimal) and value.is_finite():
            return str(value)
        raise TypeError("unsupported Bithumb JSON value")

    return json.dumps(payload, default=encode, allow_nan=False, sort_keys=True)


async def append_observations(observations: list[Observation]) -> int:
    """Write a batch atomically. First committed receipt wins a deduplication race."""
    from app.core.db import AsyncSessionLocal

    count = 0
    async with AsyncSessionLocal.begin() as session:
        for row in observations:
            table = (
                "bithumb_private_observations"
                if row.kind in PRIVATE_KINDS
                else "bithumb_market_observations"
            )
            payload = exact_json(row.payload)
            dedupe_key = None
            if row.identity is not None:
                identity = exact_json([row.kind, row.market, row.identity])
                dedupe_key = hashlib.sha256(identity.encode()).hexdigest()
            result = await session.execute(
                text(
                    f"INSERT INTO research.{table} "
                    "(kind, market, provider_time, first_received_at, payload, dedupe_key) "
                    "VALUES (:kind, :market, :provider_time, :first_received_at, "
                    "CAST(:payload AS jsonb), :dedupe_key) "
                    "ON CONFLICT (dedupe_key) DO NOTHING"
                ),
                {
                    "kind": row.kind,
                    "market": row.market,
                    "provider_time": row.provider_time,
                    "first_received_at": row.first_received_at,
                    "payload": payload,
                    "dedupe_key": dedupe_key,
                },
            )
            count += result.rowcount
    return count

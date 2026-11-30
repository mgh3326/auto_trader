"""Collect fixed-universe market data and authenticated REST observations."""

from datetime import datetime
from typing import Any

from .client import BithumbError, ReadEndpoint, Reader
from .observations import Kind, Observation, milliseconds

MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-XRP")
TRADE_COUNT = 100
CANDLE_COUNT = 60


def _rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or any(
        not isinstance(row, dict) for row in payload
    ):
        raise BithumbError("Bithumb returned an invalid list")
    return payload


async def collect_public(reader: Reader) -> list[Observation]:
    observations: list[Observation] = []
    for market in MARKETS:
        requests: tuple[tuple[Kind, ReadEndpoint, dict[str, str]], ...] = (
            ("orderbook", ReadEndpoint.ORDERBOOK, {"markets": market}),
            (
                "trade",
                ReadEndpoint.TRADES,
                {"market": market, "count": str(TRADE_COUNT)},
            ),
            (
                "candle_1m",
                ReadEndpoint.CANDLES,
                {"market": market, "count": str(CANDLE_COUNT)},
            ),
        )
        for kind, endpoint, params in requests:
            received, payload = await reader.read(endpoint, **params)
            rows = _rows(payload)
            if kind == "orderbook" and len(rows) != 1:
                raise BithumbError("Bithumb orderbook snapshot missing")
            for row in rows:
                if row.get("market") != market:
                    raise BithumbError("Bithumb returned an unexpected market")
                if kind == "orderbook":
                    units = _rows(row.get("orderbook_units"))
                    row = {**row, "orderbook_units": units[:30]}
                provider_time = milliseconds(row["timestamp"])
                # The trade example omits sequential_id. Keep such rows separately.
                sequence = row.get("sequential_id")
                identity = (
                    f"{provider_time.isoformat()}:{sequence}"
                    if kind == "trade" and type(sequence) in (str, int)
                    else None
                )
                observations.append(
                    Observation(kind, market, provider_time, received, row, identity)
                )

    received, payload = await reader.read(ReadEndpoint.VIRTUAL_WARNING)
    warnings = _rows(payload)
    for market in MARKETS:
        active = [row for row in warnings if row.get("market") == market]
        for warning in active:
            if (
                warning.get("warning_step") not in ("CAUTION", "WARNING", "DANGER")
                or not isinstance(warning.get("warning_type"), str)
                or not isinstance(warning.get("end_date"), str)
            ):
                raise BithumbError("Bithumb returned an invalid virtual asset warning")
        observations.append(
            Observation("virtual_asset_warning", market, None, received, active)
        )

    received, payload = await reader.read(ReadEndpoint.MARKET_WARNING, isDetails="true")
    market_rows = {row["market"]: row for row in _rows(payload)}
    for market in MARKETS:
        if market not in market_rows or market_rows[market].get(
            "market_warning"
        ) not in ("NONE", "CAUTION"):
            raise BithumbError("Bithumb market warning state missing or invalid")
        observations.append(
            Observation("market_warning", market, None, received, market_rows[market])
        )
    return observations


def _wallet_provider_time(row: dict[str, Any]) -> datetime | None:
    value = row.get("block_updated_at")
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else None


async def collect_private(reader: Reader) -> list[Observation]:
    received, payload = await reader.read(ReadEndpoint.ACCOUNTS)
    observations = [Observation("accounts", None, None, received, _rows(payload))]
    received, payload = await reader.read(ReadEndpoint.WALLET)
    observations.extend(
        Observation("wallet_status", None, _wallet_provider_time(row), received, row)
        for row in _rows(payload)
    )
    for market in MARKETS:
        received, payload = await reader.read(ReadEndpoint.FEES, market=market)
        if not isinstance(payload, dict):
            raise BithumbError("Bithumb returned invalid orders/chance data")
        observations.append(
            Observation("orders_chance", market, None, received, payload)
        )
    return observations

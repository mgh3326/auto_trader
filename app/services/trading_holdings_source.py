"""Read and project one holdings source for the HTTP cache."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal

from app.core.config import settings
from app.services.brokers.binance.live_account import (
    HoldingsProduct,
    holdings_account_identity,
    read_configured_account,
)
from app.services.toss_portfolio_snapshot_cache import _snapshot_cache_scope

Market = Literal["kr", "us", "crypto", "crypto_futures"]
AccountMode = Literal[
    "kis_live", "toss_live", "upbit", "manual", "binance_spot", "binance_usdm"
]
ACCOUNTS_BY_MARKET: dict[Market, tuple[AccountMode, ...]] = {
    "kr": ("kis_live", "toss_live", "manual"),
    "us": ("kis_live", "toss_live", "manual"),
    "crypto": ("upbit", "binance_spot"),
    "crypto_futures": ("binance_usdm",),
}
_NUMERIC_FIELDS = {
    "quantity": "quantity",
    "current_price": "current_price",
    "evaluation_amount": "evaluation_amount",
    "profit_loss": "profit_loss",
    "profit_rate": "profit_rate",
}


def _account_scope(account_mode: AccountMode) -> str:
    match account_mode:
        case "kis_live":
            identity = (
                settings.kis_base_url,
                settings.kis_app_key,
                settings.kis_account_no,
            )
        case "toss_live":
            try:
                identity = (_snapshot_cache_scope(settings),)
            except ValueError:
                raise HoldingsConfigurationUnavailable from None
        case "upbit":
            identity = (settings.upbit_access_key,)
        case "binance_spot" | "binance_usdm":
            identity = holdings_account_identity()
        case "manual":
            from app.mcp_server.tooling.shared import MCP_USER_ID

            identity = (settings.DATABASE_URL, MCP_USER_ID)
    material = json.dumps((settings.ENVIRONMENT, account_mode, identity))
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass(frozen=True)
class HoldingsKey:
    account_mode: AccountMode
    market: Market
    scope: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", _account_scope(self.account_mode))

    @property
    def redis_key(self) -> str:
        return f"holdings:v2:{self.account_mode}:{self.market}:{self.scope}"


@dataclass(frozen=True)
class HoldingsInventory:
    positions: list[dict[str, Any]]
    price_unavailable: bool = False
    # Manual Toss rows are shadowed at response time, independently of when
    # each source was refreshed. These indexes never leave the cache.
    manual_toss_indexes: tuple[int, ...] = ()


def _decimal_string(value: Any) -> str | None:
    if value is None:
        return None
    try:
        decimal = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(decimal, "f") if decimal.is_finite() else None


def _position(raw: dict[str, Any]) -> dict[str, Any]:
    price_as_of = raw.get("price_as_of", raw.get("price_asof"))
    if isinstance(price_as_of, datetime):
        price_as_of = price_as_of.isoformat()
    return {
        "symbol": raw.get("symbol"),
        "name": raw.get("name"),
        "average_cost": _decimal_string(
            raw.get(
                "inventory_average_cost",
                raw.get("average_cost", raw.get("avg_buy_price")),
            )
        ),
        **{
            target: _decimal_string(raw.get(target, raw.get(source)))
            for target, source in _NUMERIC_FIELDS.items()
        },
        "currency": raw.get("currency"),
        "price_as_of": price_as_of,
    }


class HoldingsConfigurationUnavailable(RuntimeError):
    """The process lacks an enabled, valid account configuration."""


async def _read_exchange_holdings(
    product: HoldingsProduct,
) -> HoldingsInventory:
    result = await read_configured_account(holdings_product=product)
    if result.get("reason") in ("disabled", "configuration_unavailable"):
        raise HoldingsConfigurationUnavailable
    if result["status"] != "ok":
        raise RuntimeError("Exchange holdings source read failed")

    positions = []
    for row in result["data"]:
        if product == "spot":
            asset = row["asset"]
            if asset == "USDT":
                continue
            with localcontext() as context:
                # Preserve every digit, including when the two balances have different scales.
                context.prec = len(row["free"]) + len(row["locked"]) + 1
                quantity = Decimal(row["free"]) + Decimal(row["locked"])
            positions.append(
                _position({"symbol": asset, "quantity": quantity, "currency": asset})
            )
        else:
            position = _position(
                {
                    "symbol": row["symbol"],
                    "quantity": row["positionAmt"],
                    "average_cost": row["entryPrice"],
                    "current_price": row["markPrice"],
                    "profit_loss": row["unRealizedProfit"],
                    "currency": "USDT",
                }
            )
            position["side"] = row["side"]
            positions.append(position)
    positions.sort(key=lambda row: (row["symbol"], row.get("side", "")))
    return HoldingsInventory(positions)


async def read_holdings_source(key: HoldingsKey) -> HoldingsInventory:
    if key.account_mode == "binance_spot":
        return await _read_exchange_holdings("spot")
    if key.account_mode == "binance_usdm":
        return await _read_exchange_holdings("usdm")

    from app.mcp_server.tooling import portfolio_holdings as holdings

    instrument = {"kr": "equity_kr", "us": "equity_us", "crypto": "crypto"}[key.market]
    match key.account_mode:
        case "kis_live":
            positions, errors = await holdings._collect_kis_positions(instrument)
        case "toss_live":
            positions, errors, succeeded = await holdings._collect_toss_api_positions(
                instrument, need_sellable=False, use_shared_snapshot=False
            )
            if not succeeded:
                raise RuntimeError("Toss holdings source is unavailable")
        case "upbit":
            positions, errors = await holdings._collect_upbit_positions(
                instrument, include_inactive=True
            )
        case "manual":
            positions, errors = await holdings._collect_manual_positions(
                user_id=holdings._MCP_USER_ID, market_filter=instrument
            )

    if errors:
        raise RuntimeError("Holdings source read failed")

    positions = sorted(
        positions, key=lambda row: (row.get("account", ""), row["symbol"])
    )
    try:
        (
            prices,
            _,
            price_errors,
            metadata,
        ) = await holdings._fetch_price_map_for_positions(positions)
    except holdings.UpbitSymbolUniverseLookupError:
        prices, metadata = {}, {}
        price_errors = {
            (instrument, row["symbol"]): "Upbit symbol universe unavailable"
            for row in positions
        }
    for row in positions:
        price_key = (instrument, row["symbol"])
        if not holdings._position_needs_current_price_refresh(row):
            continue
        if price_key in prices:
            holdings._apply_price_refresh(
                row, prices[price_key], metadata.get(price_key)
            )
        elif price_key in price_errors:
            holdings._mark_price_refresh_failed(row, price_errors[price_key])

    return HoldingsInventory(
        positions=[_position(row) for row in positions],
        price_unavailable=any(row.get("price_error") for row in positions),
        manual_toss_indexes=tuple(
            index
            for index, row in enumerate(positions)
            if key.account_mode == "manual" and str(row.get("broker")).lower() == "toss"
        ),
    )

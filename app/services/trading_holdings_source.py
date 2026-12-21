"""Read and project one holdings source for the HTTP cache."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

Market = Literal["kr", "us", "crypto"]
AccountMode = Literal["kis_live", "toss_live", "upbit", "manual"]
ACCOUNTS_BY_MARKET: dict[Market, tuple[AccountMode, ...]] = {
    "kr": ("kis_live", "toss_live", "manual"),
    "us": ("kis_live", "toss_live", "manual"),
    "crypto": ("upbit",),
}
_NUMERIC_FIELDS = {
    "quantity": "quantity",
    "average_cost": "avg_buy_price",
    "current_price": "current_price",
    "evaluation_amount": "evaluation_amount",
    "profit_loss": "profit_loss",
    "profit_rate": "profit_rate",
}


@dataclass(frozen=True)
class HoldingsKey:
    account_mode: AccountMode
    market: Market

    @property
    def redis_key(self) -> str:
        return f"holdings:v2:{self.account_mode}:{self.market}"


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
        **{
            target: _decimal_string(raw.get(target, raw.get(source)))
            for target, source in _NUMERIC_FIELDS.items()
        },
        "currency": raw.get("currency"),
        "price_as_of": price_as_of,
    }


async def read_holdings_source(key: HoldingsKey) -> HoldingsInventory:
    from app.mcp_server.tooling import portfolio_holdings as holdings

    instrument = {"kr": "equity_kr", "us": "equity_us", "crypto": "crypto"}[key.market]
    match key.account_mode:
        case "kis_live":
            positions, errors = await holdings._collect_kis_positions(instrument)
        case "toss_live":
            positions, errors, _ = await holdings._collect_toss_api_positions(
                instrument, need_sellable=False
            )
        case "upbit":
            positions, errors = await holdings._collect_upbit_positions(instrument)
        case "manual":
            positions, errors = await holdings._collect_manual_positions(
                user_id=holdings._MCP_USER_ID, market_filter=instrument
            )

    if errors:
        raise RuntimeError("Holdings source read failed")

    positions = sorted(
        positions, key=lambda row: (row.get("account", ""), row["symbol"])
    )
    prices, _, price_errors, metadata = await holdings._fetch_price_map_for_positions(
        positions
    )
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

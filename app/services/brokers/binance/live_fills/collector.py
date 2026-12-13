"""Discover symbols and stage entire trade histories before any write."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.brokers.binance.usdm_live_pilot.readiness import (
    UNIVERSE,
    ReadinessError,
)

from .client import Feed, FillClient, records
from .types import Fill, Product

PAGE_SIZE = 1000
PAGE_CAP = 100
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def token(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9]{1,40}", value):
        raise ReadinessError("invalid_binance_identifier")
    return value


def exact(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        raise ReadinessError("invalid_binance_decimal")
    return Decimal(value)


def number(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ReadinessError("invalid_binance_integer")
    return value


def milliseconds(value: datetime) -> int:
    return (value - _EPOCH) // timedelta(milliseconds=1)


def spot_symbols(body: object) -> set[str]:
    if not isinstance(body, dict):
        raise ReadinessError("invalid_spot_account")
    assets = {
        token(row["asset"])
        for row in records(body.get("balances"))
        if exact(row["free"]) != 0 or exact(row["locked"]) != 0
    }
    return {
        base + quote for base in assets for quote in assets | {"USDT"} if base != quote
    }


async def income_symbols(
    client: FillClient, since: datetime, until: datetime
) -> set[str]:
    symbols: set[str] = set()
    start, end = milliseconds(since), milliseconds(until)
    while start <= end:
        stop = min(start + 7 * 86_400_000 - 1, end)
        for page in range(1, PAGE_CAP + 1):
            rows = records(
                await client.get(
                    Feed.USD_INCOME,
                    startTime=str(start),
                    endTime=str(stop),
                    page=str(page),
                    limit=str(PAGE_SIZE),
                )
            )
            symbols.update(token(row["symbol"]) for row in rows if row["symbol"] != "")
            if len(rows) < PAGE_SIZE:
                break
        else:
            raise ReadinessError("income_page_cap")
        start = stop + 1
    return symbols


def known_symbols(product: Product, explicit: set[str]) -> set[str]:
    return explicit | UNIVERSE if product == "usdm" else set(explicit)


def parse_fill(
    row: dict, account: str, product: Product, symbol: str, received: datetime
) -> Fill:
    if row["symbol"] != symbol:
        raise ReadinessError("trade_symbol_mismatch")
    maker = row["isMaker" if product == "spot" else "maker"]
    buyer = row["isBuyer" if product == "spot" else "buyer"]
    if type(maker) is not bool or type(buyer) is not bool:
        raise ReadinessError("invalid_trade_flags")
    side = "BUY" if buyer else "SELL"
    position = row["positionSide"] if product == "usdm" else None
    if product == "usdm" and (
        position not in ("BOTH", "LONG", "SHORT") or row["side"] != side
    ):
        raise ReadinessError("invalid_trade_side")
    return Fill(
        account_fingerprint=account,
        product=product,
        symbol=symbol,
        trade_id=number(row["id"]),
        order_id=number(row["orderId"]),
        client_order_id=None,
        side=side,
        price=exact(row["price"]),
        qty=exact(row["qty"]),
        quote_qty=exact(row["quoteQty"]),
        commission=exact(row["commission"]),
        commission_asset=token(row["commissionAsset"]),
        is_maker=maker,
        realized_pnl=exact(row["realizedPnl"]) if product == "usdm" else None,
        position_side=position,
        trade_time=_EPOCH + timedelta(milliseconds=number(row["time"])),
        first_received_at=received,
        origin="unknown",
        raw_sha256=hashlib.sha256(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )


async def collect_symbol(
    client: FillClient,
    account: str,
    product: Product,
    symbol: str,
    since: datetime,
    until: datetime,
) -> list[Fill]:
    feed = Feed.SPOT_TRADES if product == "spot" else Feed.USD_TRADES
    cursor = 0
    fills: list[Fill] = []
    for _ in range(PAGE_CAP):
        rows = records(
            await client.get(
                feed, symbol=symbol, fromId=str(cursor), limit=str(PAGE_SIZE)
            )
        )
        seen: set[int] = set()
        received = datetime.now(UTC)
        for row in rows:
            fill = parse_fill(row, account, product, symbol, received)
            if fill.trade_id < cursor or fill.trade_id in seen:
                raise ReadinessError("trade_cursor_invalid")
            seen.add(fill.trade_id)
            if since <= fill.trade_time <= until:
                fills.append(fill)
        if len(rows) < PAGE_SIZE:
            return fills
        cursor = max(seen) + 1
    raise ReadinessError("trade_page_cap")

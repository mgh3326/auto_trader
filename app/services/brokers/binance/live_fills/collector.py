"""Discover symbols and stage entire trade histories before any write."""

import hashlib
import json
import re
import unicodedata
from calendar import monthrange
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.brokers.binance.usdm_live_pilot.config import UNIVERSE
from app.services.brokers.binance.usdm_live_pilot.signing import ReadinessError

from .client import BadSymbol, Feed, FillClient, records
from .types import Fill, Product

PAGE_SIZE = 1000
PAGE_CAP = 100
_DAY_MS = 86_400_000
_USDT_FIAT_QUOTES = frozenset({"EUR", "MXN", "TRY"})
_SPOT_QUOTES = _USDT_FIAT_QUOTES | {"USDT", "USDC", "FDUSD", "BTC", "ETH", "BNB"}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def token(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 40
        or any(
            not char.isalnum() and unicodedata.category(char)[0] != "M"
            for char in value
        )
    ):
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
    quotes = (assets & _SPOT_QUOTES) | {"USDT"}
    return {
        base + quote
        for base in assets
        for quote in (quotes & _USDT_FIAT_QUOTES if base == "USDT" else quotes)
        if base != quote
    }


def usdm_retention_start(now: datetime) -> datetime:
    year, month = divmod(now.year * 12 + now.month - 4, 12)
    month += 1
    return now.replace(
        year=year, month=month, day=min(now.day, monthrange(year, month)[1])
    )


def windows(since: datetime, until: datetime, days: int) -> Iterator[tuple[int, int]]:
    start, end = milliseconds(since), milliseconds(until)
    while start <= end:
        stop = min(start + days * _DAY_MS - 1, end)
        yield start, stop
        start = stop + 1


async def complete_windows(
    ranges: Iterator[tuple[int, int]],
    fetch: Callable[..., Awaitable[list[dict]]],
    failure: str,
) -> AsyncIterator[dict]:
    """Bisect full pages until every interval is proven complete."""
    calls = 0
    for bounds in ranges:
        pending = [bounds]
        while pending:
            start, stop = pending.pop()
            calls += 1
            if calls > PAGE_CAP:
                raise ReadinessError(failure)
            rows = await fetch(startTime=str(start), endTime=str(stop))
            if any(not start <= number(row["time"]) <= stop for row in rows):
                raise ReadinessError("response_outside_window")
            if len(rows) < PAGE_SIZE:
                for row in rows:
                    yield row
                continue
            if start == stop:
                raise ReadinessError(failure)
            middle = (start + stop) // 2
            pending.extend(((middle + 1, stop), (start, middle)))


async def income_symbols(
    client: FillClient, since: datetime, until: datetime
) -> set[str]:
    async def fetch(**fields: str) -> list[dict]:
        return records(
            await client.get(Feed.USD_INCOME, limit=str(PAGE_SIZE), **fields)
        )

    return {
        token(row["symbol"])
        async for row in complete_windows(
            windows(since, until, 7), fetch, "income_page_cap"
        )
        if row["symbol"] != ""
    }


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
    accepted = False

    async def fetch(**fields: str) -> list[dict]:
        nonlocal accepted
        try:
            body = await client.get(feed, symbol=symbol, limit=str(PAGE_SIZE), **fields)
        except BadSymbol:
            if accepted:
                raise ReadinessError("trade_symbol_changed") from None
            raise
        accepted = True
        rows = records(body)
        if len(rows) > PAGE_SIZE:
            raise ReadinessError("trade_page_invalid")
        return rows

    if product == "usdm" and since < usdm_retention_start(until):
        raise ReadinessError("usdm_trade_history_outside_retention")
    if product == "usdm" and since < until - timedelta(days=6):
        rows = complete_windows(windows(since, until, 7), fetch, "trade_page_cap")
    else:
        bounds = windows(since, until, 1 if product == "spot" else 7)
        rows = cursor_pages(bounds, fetch)

    found: dict[int, Fill] = {}
    async for row in rows:
        fill = parse_fill(row, account, product, symbol, datetime.now(UTC))
        if fill.trade_id in found:
            raise ReadinessError("trade_cursor_invalid")
        if since <= fill.trade_time <= until:
            found[fill.trade_id] = fill
    return list(found.values())


async def cursor_pages(
    ranges: Iterator[tuple[int, int]],
    fetch: Callable[..., Awaitable[list[dict]]],
) -> AsyncIterator[dict]:
    """Anchor at the requested time before using the trade ID cursor."""
    for start, stop in ranges:
        calls = 1
        rows = await fetch(startTime=str(start), endTime=str(stop))
        while rows:
            times = [number(row["time"]) for row in rows]
            ids = [number(row["id"]) for row in rows]
            if times != sorted(times) or ids != sorted(set(ids)):
                raise ReadinessError("trade_cursor_invalid")
            if times[0] < start:
                raise ReadinessError("response_outside_window")
            for row, time in zip(rows, times, strict=True):
                if time > stop:
                    break
                yield row
            if times[-1] > stop or len(rows) < PAGE_SIZE:
                break
            calls += 1
            if calls > PAGE_CAP:
                raise ReadinessError("trade_page_cap")
            cursor = ids[-1] + 1
            rows = await fetch(fromId=str(cursor))
            if rows and number(rows[0]["id"]) < cursor:
                raise ReadinessError("trade_cursor_invalid")

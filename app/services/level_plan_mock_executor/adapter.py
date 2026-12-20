"""Venue adapter for the level-plan mock executor (hk 8211).

The decision core and runner talk only to ``VenueAdapter``; the Binance spot
demo implementation is the single venue today. hk 8212 (Alpaca paper) adds a
second implementation behind the same protocol.

Binance spot demo specifics: the quote is the demo host's unsigned REST
``bookTicker`` (no exchange timestamp, so freshness is our own receipt time);
orders are GTC limits; fills are proven from the venue's order query and
``myTrades`` only, never assumed from a response.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Protocol

from app.services.brokers.binance.demo.quantity import venue_order_quantity
from app.services.level_plan_mock_executor.constants import (
    ABORT_STATUS_CODES,
    CLIENT_ID_PREFIX,
    VENUE_BINANCE_SPOT_DEMO,
)
from app.services.level_plans import trigger_rules
from app.services.mock_strategy.crypto_brokers import (
    BinanceCryptoDemo,
    FillEvidence,
    PreDispatchRefusal,
    build_broker,
    require_enabled,
)
from app.services.mock_strategy.crypto_orders import (
    MarketRules,
    binance_rules,
    positive,
)

TERMINAL_STATUSES = frozenset(
    {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
)


@dataclass(frozen=True, slots=True)
class VenueRules:
    market: MarketRules
    tick: Decimal

    def price_down(self, price: Decimal) -> Decimal:
        return _to_tick(price, self.tick, ROUND_FLOOR)

    def price_up(self, price: Decimal) -> Decimal:
        return _to_tick(price, self.tick, ROUND_CEILING)


def _to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    price, tick = positive(price), positive(tick)
    steps = (price / tick).to_integral_value(rounding=rounding)
    return venue_order_quantity(steps * tick)


def tick_size(info: dict) -> Decimal:
    for item in info.get("filters", ()):
        if item.get("filterType") == "PRICE_FILTER":
            return positive(item["tickSize"])
    raise ValueError("venue price tick missing")


class VenueAdapter(Protocol):
    venue: str
    account_ref: str
    quote_session: str
    quote_venue: str

    async def rules(self, symbol: str) -> VenueRules: ...
    async def quote(self, symbol: str) -> trigger_rules.Quote: ...
    async def free_balance(self, asset: str) -> Decimal: ...
    async def place_limit(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
        confirm: bool,
        strategy: str | None = None,
    ) -> FillEvidence: ...
    async def evidence(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
    ) -> FillEvidence: ...
    async def cancel(
        self, *, symbol: str, client_order_id: str, confirm: bool
    ) -> None: ...
    async def confirm_absence(
        self, order: Any, *, window_start: datetime, other_order_ids: frozenset[str]
    ) -> bool: ...
    async def aclose(self) -> None: ...


def _limit_evidence(
    body: dict, *, symbol: str, side: str, qty: Decimal, price: Decimal, cid: str
) -> FillEvidence:
    expected = {
        "symbol": symbol,
        "side": side.upper(),
        "type": "LIMIT",
        "clientOrderId": cid,
    }
    if any(body.get(key) != value for key, value in expected.items()):
        raise ValueError("broker order identity mismatch")
    if (
        positive(body["origQty"]) != qty
        or positive(body["price"]) != price
        or not str(body.get("orderId", ""))
    ):
        raise ValueError("broker order size/price/id mismatch")
    filled = Decimal(str(body["executedQty"]))
    if not filled.is_finite() or filled < 0 or filled > qty:
        raise ValueError("invalid broker fill quantity")
    status = body["status"]
    if status == "FILLED" and filled != qty:
        raise ValueError("incomplete filled response")
    average = None
    if filled:
        average = positive(body["cummulativeQuoteQty"]) / filled
    return FillEvidence(
        str(body["orderId"]), status, filled, average, status in TERMINAL_STATUSES
    )


class BinanceEntryRefusal(PreDispatchRefusal):
    def __str__(self) -> str:
        return self.reason_class


class BinanceSpotLimitAdapter:
    """Binance spot demo limit orders over the existing demo execution client."""

    venue = VENUE_BINANCE_SPOT_DEMO
    quote_session = "crypto_24h"
    quote_venue = "BINANCE"
    pre_dispatch_refusal_types = (BinanceEntryRefusal,)

    def __init__(
        self, demo: BinanceCryptoDemo, *, clock: Callable[[], datetime] | None = None
    ):
        if demo.futures:
            raise ValueError("spot demo broker required")
        self.demo = demo
        self.client = demo.client
        self.account_ref = demo.account_ref
        self._clock = clock or (lambda: datetime.now(UTC))

    async def rules(self, symbol: str) -> VenueRules:
        info = await self.client.get_symbol_info(symbol=symbol)
        return VenueRules(binance_rules(info), tick_size(info))

    async def quote(self, symbol: str) -> trigger_rules.Quote:
        body = await self.client.get_book_ticker(symbol=symbol)
        # Receipt time: the REST reply has no exchange timestamp.
        observed = self._clock()
        return trigger_rules.Quote(
            session=self.quote_session,
            venue=self.quote_venue,
            observed_at=observed,
            best_bid=positive(body["bidPrice"]),
            best_ask=positive(body["askPrice"]),
            bid_depth=positive(body["bidQty"]),
        )

    async def free_balance(self, asset: str) -> Decimal:
        return (await self.client.get_asset_balance(asset=asset)).free

    async def check_entry_after_claim(self, symbol: str) -> None:
        """Recheck E1 after the Python entry CAS commits and before the POST."""
        from app.core.db import AsyncSessionLocal
        from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

        try:
            async with AsyncSessionLocal() as session:
                competing = await BinanceDemoLedgerService(
                    session
                ).has_e1_entry_exposure(symbol)
        except Exception as exc:
            raise BinanceEntryRefusal("binance_demo_e1_exposure_unreadable") from exc
        if competing:
            raise BinanceEntryRefusal("binance_demo_e1_entry_exposure")

    async def _with_net_fill(
        self, evidence: FillEvidence, *, symbol: str, side: str
    ) -> FillEvidence:
        """Buy fills carry the base-asset commission; ``held_qty`` is the net."""
        if side != "buy" or not evidence.filled_qty:
            return evidence
        trades = await self.client.get_order_trades(
            symbol=symbol, order_id=evidence.broker_order_id
        )
        total, base_fee = Decimal("0"), Decimal("0")
        base = symbol.removesuffix("USDT")
        for trade in trades:
            if (
                trade.get("symbol") != symbol
                or str(trade.get("orderId")) != evidence.broker_order_id
                or trade.get("isBuyer") is not True
            ):
                raise ValueError("demo trade attribution mismatch")
            total += positive(trade["qty"])
            fee = Decimal(str(trade["commission"]))
            if not fee.is_finite() or fee < 0:
                raise ValueError("invalid demo commission")
            if trade["commissionAsset"] == base:
                base_fee += fee
        if total != evidence.filled_qty or not 0 <= base_fee < total:
            raise ValueError("demo trade coverage incomplete")
        return FillEvidence(
            evidence.broker_order_id,
            evidence.status,
            total,
            evidence.price,
            evidence.terminal,
            total - base_fee,
        )

    async def _with_stop_fill_time(
        self, evidence: FillEvidence, *, symbol: str, client_order_id: str
    ) -> FillEvidence:
        if not evidence.filled_qty or not client_order_id.startswith(
            f"{CLIENT_ID_PREFIX}-s"
        ):
            return evidence
        try:
            trades = await self.client.get_order_trades(
                symbol=symbol, order_id=evidence.broker_order_id
            )
            times: dict[int, datetime] = {}
            total = Decimal(0)
            for trade in trades:
                trade_id = trade["id"]
                millis = trade["time"]
                if (
                    type(trade_id) is not int
                    or trade_id in times
                    or trade.get("symbol") != symbol
                    or str(trade.get("orderId")) != evidence.broker_order_id
                    or trade.get("isBuyer") is not False
                    or type(millis) is not int
                    or millis <= 0
                ):
                    return evidence
                total += positive(trade["qty"])
                times[trade_id] = datetime.fromtimestamp(millis / 1000, UTC)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None) or getattr(
                exc, "status_code", None
            )
            if status in ABORT_STATUS_CODES:
                return replace(evidence, stop_time_abort_status=status)
            # The order already proves the fill. Incomplete trade detail only loses its time.
            return evidence
        if total != evidence.filled_qty:
            return evidence
        return replace(evidence, first_fill_at=min(times.values()))

    async def place_limit(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
        confirm: bool,
        strategy: str | None = None,
    ) -> FillEvidence:
        del strategy  # this venue takes its attribution from the journal
        require_enabled(self.venue, confirm=confirm)
        result = await self.client.submit_order(
            symbol=symbol,
            side=side.upper(),
            order_type="LIMIT",
            qty=venue_order_quantity(qty),
            price=venue_order_quantity(price),
            time_in_force="GTC",
            client_order_id=client_order_id,
            confirm=confirm,
        )
        if not hasattr(result, "raw_response_redacted"):
            raise ValueError("operator gate not passed; no order placed")
        evidence = _limit_evidence(
            result.raw_response_redacted,
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            cid=client_order_id,
        )
        if side == "sell":
            return await self._with_stop_fill_time(
                evidence, symbol=symbol, client_order_id=client_order_id
            )
        return await self._with_net_fill(evidence, symbol=symbol, side=side)

    async def evidence(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
    ) -> FillEvidence:
        body = await self.client.get_order_status(
            symbol=symbol, client_order_id=client_order_id
        )
        evidence = _limit_evidence(
            body, symbol=symbol, side=side, qty=qty, price=price, cid=client_order_id
        )
        if side == "sell":
            return await self._with_stop_fill_time(
                evidence, symbol=symbol, client_order_id=client_order_id
            )
        return await self._with_net_fill(evidence, symbol=symbol, side=side)

    async def cancel(self, *, symbol: str, client_order_id: str, confirm: bool) -> None:
        require_enabled(self.venue, confirm=confirm)
        await self.client.cancel_order(
            symbol=symbol, client_order_id=client_order_id, confirm=confirm
        )

    async def confirm_absence(
        self, order: Any, *, window_start: datetime, other_order_ids: frozenset[str]
    ) -> bool:
        return await self.demo.confirm_absence(
            order, window_start=window_start, other_order_ids=other_order_ids
        )

    async def aclose(self) -> None:
        await self.demo.aclose()


async def build_binance_spot_adapter(
    *, confirm: bool, read_only: bool
) -> BinanceSpotLimitAdapter:
    """Gated adapter: all spot demo gates, host allowlist and fingerprint apply."""
    demo = await build_broker(
        VENUE_BINANCE_SPOT_DEMO, confirm=confirm, read_only=read_only
    )
    if not isinstance(demo, BinanceCryptoDemo):
        raise ValueError("spot demo broker required")
    return BinanceSpotLimitAdapter(demo)


__all__ = [
    "BinanceSpotLimitAdapter",
    "PreDispatchRefusal",
    "VenueAdapter",
    "VenueRules",
    "build_binance_spot_adapter",
    "tick_size",
]

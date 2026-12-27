"""Demo-only broker evidence and the existing recorder's send fence."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from hashlib import sha256
from os import environ
from time import time
from typing import Literal

import httpx
from pydantic import BaseModel

from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.brokers.binance.demo_scalping.market_data import (
    build_demo_data_client,
)
from app.services.brokers.binance.spot_demo.mcp_orders import (
    ABSENCE_MIN_AGE_SECONDS,
    MAX_ORDER_NOTIONAL_USDT,
    OrderIntent,
    OrderRefused,
    SymbolRules,
    _exact_trades,
    classify_http_failure,
    parse_symbol_rules,
    validate_against_rules,
)
from app.services.level_plan_mock_executor.adapter import (
    TERMINAL_STATUSES,
    _limit_evidence,
)
from app.services.mock_strategy.crypto_brokers import BinanceCryptoDemo, require_enabled
from app.services.mock_strategy.crypto_orders import positive
from app.services.mock_strategy.recorder import MockStrategyRecorder
from app.services.mock_strategy.recorder import OrderIntent as RecordedIntent
from app.services.zone_ladder_mock.core import (
    BUDGET,
    HOUR,
    MINUTE,
    SYMBOLS,
    WEIGHTS,
    ZERO,
    Bar,
    Zone,
)
from app.services.zone_ladder_mock.journal import Leg

VENUE = "binance_spot_demo"
GATE = "ZONE_LADDER_MOCK_ENABLED"
STRATEGY = "zone_ladder_mock.v1"
ABORT = frozenset({401, 403, 418, 429})
OPEN = frozenset({"NEW", "PARTIALLY_FILLED", "PENDING_NEW"})


class CandleGap(ValueError):
    """A requested closed candle is missing or invalid."""


class Unresolved(RuntimeError):
    """A prior mutation or its fill evidence is still unresolved."""


class ExpectedHold(Unresolved):
    """A contract-defined safety hold that does not make a pass fail."""

    def __init__(self, reason: str, *, available: Decimal = ZERO):
        super().__init__(reason)
        self.available = available


def require_confirm(confirm: bool) -> None:
    if environ.get(GATE) != "true":
        raise ValueError("ZONE_LADDER_MOCK_ENABLED=true 필요")
    require_enabled(VENUE, confirm=confirm)


def grid(value: Decimal, step: Decimal, *, up: bool = False) -> Decimal:
    return (value / step).to_integral_value(
        rounding=ROUND_UP if up else ROUND_DOWN
    ) * step


def make_leg(
    rules: SymbolRules,
    name: str,
    side: Literal["buy", "sell"],
    qty: Decimal,
    price: Decimal,
    tif: Literal["GTC", "IOC"] = "GTC",
) -> Leg:
    size = grid(qty, rules.step_size)
    if size <= 0:
        raise OrderRefused("qty_below_min", "quantity below one lot")
    leg = Leg(name=name, side=side, qty=size, price=price, tif=tif)
    validate_against_rules(
        OrderIntent(rules.symbol, side.upper(), "LIMIT", size, price, tif, None),
        rules,
        reference_price=price,
    )
    return leg


class MarketData:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    @classmethod
    def open(cls) -> httpx.AsyncClient:
        return build_demo_data_client()

    async def bid(self, symbol: str) -> Decimal:
        quote = await self._get("ticker/bookTicker", symbol)
        if quote["symbol"] != symbol:
            raise ValueError("invalid_book_symbol")
        return positive(quote["bidPrice"])

    async def info(self, symbol: str) -> dict:
        body = await self._get("exchangeInfo", symbol)
        return body["symbols"][0]

    async def _get(self, path: str, symbol: str, **params):
        if symbol not in SYMBOLS:
            raise ValueError("unsupported_symbol")
        response = await self.client.get(
            f"https://demo-api.binance.com/api/v3/{path}",
            params={"symbol": symbol, **params},
        )
        response.raise_for_status()
        return response.json()

    async def bars(self, symbol: str, step: int, start: int, end: int) -> list[Bar]:
        if step not in (MINUTE, HOUR) or start % step or end % step or start > end:
            raise ValueError("invalid_candle_range")
        bars = []
        for page in range(start, end, 1000 * step):
            stop = min(end, page + 1000 * step)
            rows = await self._get(
                "klines",
                symbol,
                interval="1m" if step == MINUTE else "1h",
                startTime=page * 1000,
                endTime=stop * 1000 - 1,
                limit=(stop - page) // step,
            )
            if not isinstance(rows, list) or len(rows) != (stop - page) // step:
                raise CandleGap(f"gap_{'minutes' if step == MINUTE else 'hours'}")
            for stamp, row in zip(range(page, stop, step), rows, strict=True):
                if (
                    not isinstance(row, list)
                    or len(row) < 7
                    or row[0] != stamp * 1000
                    or row[6] != (stamp + step) * 1000 - 1
                ):
                    raise CandleGap("invalid_candle_time")
                try:
                    bar = Bar(stamp, *(positive(item) for item in row[1:5]))
                except (ValueError, TypeError, ArithmeticError) as exc:
                    raise CandleGap("invalid_candle_ohlc") from exc
                if (
                    not bar.low
                    <= min(bar.open, bar.close)
                    <= max(bar.open, bar.close)
                    <= bar.high
                ):
                    raise CandleGap("invalid_candle_ohlc")
                bars.append(bar)
        return bars


class Trade(BaseModel, frozen=True):
    id: str
    qty: Decimal
    price: Decimal
    time_ms: int
    base_fee: Decimal


class Evidence(BaseModel, frozen=True):
    order_id: str
    status: str
    trades: tuple[Trade, ...] = ()

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def qty(self) -> Decimal:
        return sum((t.qty for t in self.trades), ZERO)


class FillUnproven(Unresolved):
    """Matched order status is usable to cancel, never to size a trade."""

    def __init__(self, order: Evidence):
        super().__init__("fill_evidence_pending")
        self.order = order


class Orders:
    def __init__(
        self,
        demo: BinanceCryptoDemo | None,
        recorder: MockStrategyRecorder,
        *,
        account_ref: str,
        clock: Callable[[], float] = time,
    ):
        if demo is not None and (demo.futures or demo.account_ref != account_ref):
            raise ValueError("spot demo account mismatch")
        self.demo = demo
        self.account_ref = account_ref
        self.recorder = recorder
        self.clock = clock

    @property
    def client(self):
        if self.demo is None:
            raise ValueError("read-only order journal")
        return self.demo.client

    def cid(self, zone: Zone, leg: Leg) -> str:
        digest = sha256(f"{self.account_ref}:{zone.key}:{leg.name}".encode())
        return f"zl-{digest.hexdigest()[:30]}"

    async def read(
        self,
        zone: Zone,
        leg: Leg,
        *,
        dry_run: bool,
        siblings: Sequence[Leg] = (),
    ) -> Evidence | None:
        cid = self.cid(zone, leg)
        row = await self.recorder.get(cid, read_only=dry_run)
        if row is None or row.status == "planned":
            return None
        if row.status == "rejected" and row.meta.get("no_order_proven") is True:
            return Evidence(order_id="", status="REJECTED")
        cached = row.meta.get("zone_evidence")
        old = Evidence.model_validate(cached) if cached is not None else None
        if dry_run:
            if old is None:
                raise Unresolved("order_evidence_pending")
            return old
        if old is not None and old.terminal:
            return old
        try:
            params = (
                {"broker_order_id": row.broker_order_id} if row.broker_order_id else {}
            )
            body = await self.client.get_order_status(
                symbol=zone.symbol,
                client_order_id=cid,
                **params,
            )
        except BinanceDemoOrderNotFound:
            claimed = row.meta.get("zone_claimed_at")
            if (
                row.status in {"sending", "uncertain"}
                and not row.broker_order_id
                and old is None
                and isinstance(claimed, str)
            ):
                start = datetime.fromisoformat(claimed)
                now = datetime.now(UTC)
                if (
                    (now - start).total_seconds() >= ABSENCE_MIN_AGE_SECONDS
                    and await self._has_no_attributable_trades(
                        zone, leg, siblings, start, now
                    )
                ):
                    settled = await self.recorder.confirm_binance_spot_absence(
                        cid,
                        account_ref=self.account_ref,
                    )
                    if (
                        settled.status == "rejected"
                        and settled.meta.get("no_order_proven") is True
                    ):
                        return Evidence(order_id="", status="REJECTED")
            raise Unresolved("order_lookup_missing") from None
        if body.get("status") == "CANCELED" and row.broker_order_id is not None:
            # Check the previously bound ID before accepting the replacement CID.
            if str(body.get("orderId")) != row.broker_order_id:
                raise Unresolved("order_identity_mismatch")
            body = {**body, "clientOrderId": cid}
        order = _matched_order(body, zone, leg, cid)
        if row.broker_order_id not in (None, order.order_id):
            raise Unresolved("order_identity_mismatch")
        if not row.broker_order_id:
            await self.recorder.update(
                cid,
                status="accepted",
                broker_order_id=order.order_id,
            )
        try:
            trades = await self._fill_trades(zone, leg, body, cid)
            if old is not None and any(t not in trades for t in old.trades):
                raise Unresolved("trade_evidence_regressed")
        except (
            Unresolved,
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            httpx.HTTPError,
        ) as exc:
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code in ABORT
            ):
                raise
            raise FillUnproven(order) from exc
        proven = Evidence(order_id=order.order_id, status=order.status, trades=trades)
        status = "accepted"
        if proven.terminal:
            status = "closed" if trades else "canceled"
        elif trades:
            status = "partially_filled"
        await self.recorder.update(
            cid,
            status=status,
            broker_order_id=proven.order_id,
            meta={"zone_evidence": proven.model_dump(mode="json")},
        )
        return proven

    async def _fill_trades(
        self, zone: Zone, leg: Leg, body: dict, cid: str
    ) -> tuple[Trade, ...]:
        order = _limit_evidence(
            body,
            symbol=zone.symbol,
            side=leg.side,
            qty=leg.qty,
            price=leg.price,
            cid=cid,
        )
        trades = ()
        if order.filled_qty:
            payload = _exact_trades(
                await self.client.get_order_trades(
                    symbol=zone.symbol,
                    order_id=order.broker_order_id,
                ),
                zone.symbol,
                order.broker_order_id,
            )
            if payload is None:
                raise Unresolved("trade_read_incomplete")
            trades = tuple(
                _trade(t, zone.symbol.removesuffix("USDT"), leg.side == "buy")
                for t in payload
            )
            if sum((t.qty for t in trades), ZERO) != order.filled_qty or sum(
                (t.qty * t.price for t in trades), ZERO
            ) != Decimal(body["cummulativeQuoteQty"]):
                raise Unresolved("trade_total_mismatch")
        return trades

    async def _has_no_attributable_trades(
        self,
        zone: Zone,
        leg: Leg,
        siblings: Sequence[Leg],
        start: datetime,
        end: datetime,
    ) -> bool:
        other_order_ids = set()
        for sibling in siblings:
            if sibling.name == leg.name:
                continue
            row = await self.recorder.get(self.cid(zone, sibling), read_only=False)
            if row is not None and row.broker_order_id:
                other_order_ids.add(row.broker_order_id)
        window_ms = 24 * HOUR * 1000
        first_ms, last_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        for begin_ms in range(first_ms, last_ms + 1, window_ms):
            trades = await self.client.get_symbol_trades_since(
                symbol=zone.symbol,
                start_time_ms=begin_ms,
                end_time_ms=min(begin_ms + window_ms - 1, last_ms),
            )
            if len(trades) >= 1000:
                return False
            for trade in trades:
                identity = str(trade.get("orderId", ""))
                if (
                    trade.get("symbol") != zone.symbol
                    or not identity.isascii()
                    or not identity.isdecimal()
                    or type(trade.get("isBuyer")) is not bool
                ):
                    return False
                if identity not in other_order_ids and trade["isBuyer"] is (
                    leg.side == "buy"
                ):
                    return False
        return True

    async def preflight(self, zone: Zone, legs: list[Leg]) -> None:
        cost = sum((leg.qty * leg.price for leg in legs), ZERO)
        if (await self.client.get_asset_balance(asset="USDT")).free < cost:
            raise OrderRefused(
                "insufficient_free_balance", "ladder funding unavailable"
            )
        if zone.symbol == "BNBUSDT":
            # BNB can also be the commission asset of a BNB sell. Do not open
            # inventory that could pull unrelated BNB into this candidate.
            balance = await self.client.get_asset_balance(asset="BNB")
            if balance.free + balance.locked:
                raise OrderRefused("unowned_bnb_balance", "BNB fee inventory is shared")

    async def submit(
        self,
        zone: Zone,
        leg: Leg,
        *,
        confirm: bool,
        inventory: Decimal | None = None,
    ) -> bool:
        """Return whether the venue acknowledged the order. Ambiguity raises."""
        require_confirm(confirm)
        if (
            zone.symbol not in SYMBOLS
            or zone.sign != 1
            or zone.exclusion is not None
            or not ZERO < leg.qty * leg.price <= MAX_ORDER_NOTIONAL_USDT
        ):
            raise ValueError("invalid_zone_order")
        if leg.side == "buy":
            allowed = {
                f"buy-{i}": (level, weight)
                for i, (level, weight) in enumerate(
                    zip(zone.levels, WEIGHTS, strict=True)
                )
            }
            level, weight = allowed[leg.name]
            if (
                leg.tif != "GTC"
                or not zone.stop <= leg.price <= level
                or leg.qty * leg.price > BUDGET * weight
            ):
                raise ValueError("invalid_ladder_rung")
        if leg.tif == "GTC" and self.clock() >= zone.expiry:
            raise Unresolved("gtc_window_expired")
        cid = self.cid(zone, leg)
        asset = "USDT" if leg.side == "buy" else zone.symbol.removesuffix("USDT")
        required = leg.qty * leg.price if leg.side == "buy" else leg.qty
        balance = await self.client.get_asset_balance(asset=asset)
        if leg.side == "sell":
            if inventory is None or required > inventory:
                raise Unresolved("sell_inventory_unproven")
            shared = asset == "BNB" and balance.free + balance.locked > inventory
            if balance.free < required:
                raise ExpectedHold(
                    "insufficient_free_balance",
                    available=ZERO if shared else balance.free,
                )
            if shared:
                raise ExpectedHold("sell_inventory_unproven")
        elif balance.free < required:
            raise Unresolved("insufficient_free_balance")
        await self.recorder.record(
            RecordedIntent(
                strategy_id=STRATEGY,
                venue=VENUE,
                account_ref=self.account_ref,
                episode_id=zone.key,
                symbol=zone.symbol,
                side=leg.side,
                qty=leg.qty,
                notional=None,
                client_order_id=cid,
                exit_due_at=datetime.fromtimestamp(zone.expiry, UTC),
                meta={"zone_arm": zone.arm, "leg": leg.model_dump(mode="json")},
            )
        )
        if not await self.recorder.claim(
            cid,
            entry_dispatch={
                "zone_claimed_at": datetime.now(UTC).isoformat(),
            },
        ):
            raise Unresolved("order_already_claimed")
        if leg.tif == "GTC" and self.clock() >= zone.expiry:
            await self.recorder.update(
                cid,
                status="rejected",
                meta={"no_order_proven": True},
            )
            raise Unresolved("gtc_window_expired")
        ack = None
        try:
            result = await self.client.submit_order(
                symbol=zone.symbol,
                side=leg.side.upper(),
                order_type="LIMIT",
                qty=leg.qty,
                price=leg.price,
                time_in_force=leg.tif,
                client_order_id=cid,
                confirm=confirm,
            )
            ack = _matched_order(result.raw_response_redacted, zone, leg, cid)
            await self.recorder.update(
                cid,
                status="accepted",
                broker_order_id=ack.order_id,
            )
        except httpx.HTTPStatusError as exc:
            definite, code, _ = classify_http_failure(exc)
            # Only filter/parameter errors prove that this matching-engine
            # order could not have been created. -2010 includes duplicate IDs.
            if definite and code in {-1013, -1100, -1102, -1111, -1121, -1128, -1130}:
                no_fill = Evidence(order_id="", status="REJECTED")
                await self.recorder.update(
                    cid,
                    status="rejected",
                    meta={"zone_evidence": no_fill.model_dump(mode="json")},
                )
                return False
            await self.recorder.update(cid, status="uncertain")
            raise
        except Exception:
            await self.recorder.update(
                cid,
                status="uncertain",
                broker_order_id=ack.order_id if ack is not None else None,
            )
            raise
        return True

    async def cancel(self, zone: Zone, leg: Leg, *, confirm: bool) -> None:
        require_confirm(confirm)
        await self.client.cancel_order(
            symbol=zone.symbol,
            client_order_id=self.cid(zone, leg),
            confirm=confirm,
        )


def _matched_order(body: dict, zone: Zone, leg: Leg, cid: str) -> Evidence:
    expected = {
        "symbol": zone.symbol,
        "side": leg.side.upper(),
        "type": "LIMIT",
        "clientOrderId": cid,
        "timeInForce": leg.tif,
    }
    identity = str(body.get("orderId", ""))
    status = body.get("status")
    if (
        any(body.get(key) != value for key, value in expected.items())
        or positive(body.get("origQty")) != leg.qty
        or positive(body.get("price")) != leg.price
        or not identity.isascii()
        or not identity.isdecimal()
        or int(identity) <= 0
        or status not in OPEN | TERMINAL_STATUSES
    ):
        raise Unresolved("order_identity_mismatch")
    return Evidence(order_id=identity, status=status)


def _trade(row: dict, base: str, buy: bool) -> Trade:
    fee = Decimal(str(row["commission"]))
    qty = positive(row["qty"])
    if (
        row["isBuyer"] is not buy
        or not fee.is_finite()
        or fee < ZERO
        or not isinstance(row["commissionAsset"], str)
        or type(row["time"]) is not int
        or row["time"] <= 0
        or (row["commissionAsset"] == base and fee >= qty)
    ):
        raise Unresolved("invalid_trade_evidence")
    return Trade(
        id=str(row["id"]),
        qty=qty,
        price=positive(row["price"]),
        time_ms=row["time"],
        base_fee=fee if row["commissionAsset"] == base else ZERO,
    )


def rules_for(symbol: str, info: dict) -> SymbolRules:
    rules = parse_symbol_rules(info)
    if (
        rules.symbol != symbol
        or rules.base_asset != symbol.removesuffix("USDT")
        or rules.quote_asset != "USDT"
        or not all(
            v.is_finite() and v > 0
            for v in (
                rules.step_size,
                rules.tick_size,
                rules.min_qty,
                rules.min_notional,
            )
        )
    ):
        raise ValueError("invalid_symbol_rules")
    return rules

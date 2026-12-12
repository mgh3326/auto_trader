"""Fakes for the Alpaca paper adapter and executor tests (hk 8212)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperOrderNotFound,
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.schemas import (
    AccountSnapshot,
    Asset,
    CashBalance,
    Fill,
    MarketClock,
    Order,
    OrderRequest,
    Position,
)
from app.services.level_plan_mock_executor import core
from app.services.level_plan_mock_executor.alpaca_adapter import (
    AlpacaPaperLimitAdapter,
)
from app.services.level_plans import trigger_rules

from .helpers import FakeRecorder, batch_payload, plan

D = Decimal

# 2026-12-03 is a Thursday (EST, UTC-5): pre 09:00-14:30Z, regular 14:30-21:00Z,
# post 21:00-01:00Z. The IEX feed (the only quote source) covers 08:00-17:00 ET.
EARLY = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)  # 07:00 ET: session, no IEX quote
PRE = datetime(2026, 12, 3, 13, 30, 0, tzinfo=UTC)  # 08:30 ET
REGULAR = datetime(2026, 12, 3, 16, 0, 0, tzinfo=UTC)  # 11:00 ET
POST = datetime(2026, 12, 3, 21, 30, 0, tzinfo=UTC)  # 16:30 ET
LATE = datetime(2026, 12, 3, 23, 0, 0, tzinfo=UTC)  # 18:00 ET: session, no IEX quote
NIGHT = datetime(2026, 12, 4, 2, 0, 0, tzinfo=UTC)  # 21:00 ET
SATURDAY = datetime(2026, 12, 5, 16, 0, 0, tzinfo=UTC)


def us_plan(session="us_pre", **overrides) -> core.PlanView:
    params = {
        "quote_field": "best_ask",
        "comparison": "lte",
        "price": "100",
        "session": session,
        "venue": "US",
        "max_quote_age_seconds": "5",
    }
    base = {
        "market": "us",
        "symbol": "AAPL",
        "session": session,
        "venue": "US",
        "account_type": "mock",
        "trigger_params": params,
        "price_lower": D("100"),
        "price_upper": D("101"),
        "quantity": D("2"),
        "target_price": D("110"),
        "stop_price": D("95"),
        "invalidation_price": D("90"),
    }
    return plan(**{**base, **overrides})


def us_payload(*plans, batch_id=3) -> dict:
    return {**batch_payload(*plans, batch_id=batch_id), "market": "us"}


class AlpacaFake:
    """A paper account: orders, positions, a movable IEX book and a clock."""

    def __init__(self, *, now: datetime, bid="99.5", ask="99.9"):
        self.now = now
        self.bid, self.ask = D(bid), D(ask)
        self.orders: dict[str, Order] = {}
        self.by_id: dict[str, str] = {}
        self.fills: dict[str, list[Fill]] = {}
        self.positions: dict[str, Decimal] = {}
        self.submitted: list[OrderRequest] = []
        self.cancels: list[str] = []
        self.buying_power = D("100000")
        self.account_status = "ACTIVE"
        self.fail_submit: Exception | None = None
        self.cancel_error: Exception | None = None
        self.hide_orders = False
        self.auto_fill = True
        self.counter = 0
        self.quote_time: datetime | None = None
        self.quote_calls = 0
        self.open_order_queries: list[tuple[str, str]] = []
        self.open_orders_malformed = False
        self.position_reads = 0
        #: symbol -> raw 5-minute bar objects the data API serves
        self.bars: dict[str, list[dict]] = {}
        self.bar_requests: list[dict] = []
        self.bars_error: Exception | None = None
        #: extra top-level keys of the next bars answers (a page token, ...)
        self.bars_extra: dict = {}

    # ----- trading service ---------------------------------------------
    async def get_account(self):
        return AccountSnapshot(
            id="acct-1",
            buying_power=self.buying_power,
            cash=self.buying_power,
            portfolio_value=self.buying_power,
            status=self.account_status,
            trading_blocked=False,
            account_blocked=False,
        )

    async def get_cash(self):
        return CashBalance(cash=self.buying_power, buying_power=self.buying_power)

    async def get_clock(self):
        return MarketClock(timestamp=self.now, is_open=REGULAR_OPEN(self.now))

    async def list_open_orders(self, *, symbol, side):
        self.open_order_queries.append((symbol, side))
        if self.open_orders_malformed:
            raise AlpacaPaperRequestError("malformed open-orders response")
        return [
            o
            for o in self.orders.values()
            if o.symbol == symbol
            and o.side == side
            and o.status in {"new", "partially_filled", "accepted"}
        ]

    async def get_asset(self, symbol):
        return Asset(
            id="a-" + symbol,
            symbol=symbol,
            status="active",
            tradable=True,
            asset_class="us_equity",
        )

    def available(self, symbol) -> Decimal:
        held = self.positions.get(symbol, D(0))
        reserved = sum(
            (
                o.qty - (o.filled_qty or D(0))
                for o in self.orders.values()
                if o.symbol == symbol
                and o.side == "sell"
                and o.status in {"new", "partially_filled"}
            ),
            D(0),
        )
        return held - reserved

    async def get_position(self, symbol):
        self.position_reads += 1
        held = self.positions.get(symbol, D(0))
        if held == 0:
            return None
        return Position(
            asset_id="a-" + symbol,
            symbol=symbol,
            qty=held,
            qty_available=self.available(symbol),
            avg_entry_price=D("100"),
            side="long",
        )

    async def submit_order(self, request: OrderRequest) -> Order:
        if self.fail_submit is not None:
            exc, self.fail_submit = self.fail_submit, None
            raise exc
        self.submitted.append(request)
        self.counter += 1
        order = Order(
            id=f"ord-{self.counter}",
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            qty=request.qty,
            filled_qty=D(0),
            side=request.side,
            type=request.type,
            time_in_force=request.time_in_force,
            status="new",
            limit_price=request.limit_price,
            submitted_at=self.now,
        )
        self.orders[request.client_order_id] = order
        self.by_id[order.id] = request.client_order_id
        if self.auto_fill and (
            (order.side == "buy" and self.ask <= order.limit_price)
            or (order.side == "sell" and self.bid >= order.limit_price)
        ):
            self.fill(request.client_order_id)
        return self.orders[request.client_order_id]

    def fill(self, cid: str, qty: Decimal | None = None) -> None:
        order = self.orders[cid]
        want = order.qty if qty is None else qty
        delta = want - (order.filled_qty or D(0))
        sign = 1 if order.side == "buy" else -1
        self.positions[order.symbol] = (
            self.positions.get(order.symbol, D(0)) + sign * delta
        )
        self.orders[cid] = order.model_copy(
            update={
                "filled_qty": want,
                "filled_avg_price": order.limit_price,
                "status": "filled" if want == order.qty else "partially_filled",
            }
        )
        self.fills.setdefault(order.id, []).append(
            Fill(
                id=f"f-{order.id}-{len(self.fills.get(order.id, []))}",
                activity_type="FILL",
                symbol=order.symbol,
                qty=delta,
                price=order.limit_price,
                side=order.side,
                order_id=order.id,
                transaction_time=self.now,
            )
        )

    async def cancel_order(self, order_id: str) -> None:
        self.cancels.append(self.by_id[order_id])
        if self.cancel_error is not None:
            raise self.cancel_error
        cid = self.by_id[order_id]
        order = self.orders[cid]
        if order.status in {"new", "partially_filled"}:
            self.orders[cid] = order.model_copy(update={"status": "canceled"})

    async def get_order_by_client_order_id(self, cid, *, report_not_found=False):
        if self.hide_orders or cid not in self.orders:
            raise AlpacaPaperOrderNotFound("404", status_code=404)
        return self.orders[cid]

    # ----- the gated broker surface the adapter uses --------------------
    async def fills_for_order(self, order: Order):
        return list(self.fills.get(order.id, []))

    @property
    def service(self):
        return self

    # ----- the data API -------------------------------------------------
    def _bars_answer(self, symbol: str, params: dict):
        self.bar_requests.append({"symbol": symbol, **params})
        if self.bars_error is not None:
            raise self.bars_error
        rows = [
            raw
            for raw in self.bars.get(symbol, [])
            if params["start"] <= raw["t"] <= params["end"]
        ]
        payload = {
            "symbol": symbol,
            "bars": rows or None,
            "next_page_token": None,
            **self.bars_extra,
        }
        return SimpleNamespace(raise_for_status=lambda: None, text=json.dumps(payload))

    async def get(self, url, params=None):
        symbol = url.split("/")[3]
        if url.endswith("/bars"):
            return self._bars_answer(symbol, params)
        self.quote_calls += 1
        stamp = (self.quote_time or self.now - timedelta(seconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.123456789Z"
        )
        payload = {
            "symbol": symbol,
            "quote": {
                "t": stamp,
                "bp": float(self.bid),
                "ap": float(self.ask),
                "bs": 1,
                "as": 1,
            },
        }
        return SimpleNamespace(raise_for_status=lambda: None, text=json.dumps(payload))

    async def aclose(self):
        return None


def REGULAR_OPEN(now: datetime) -> bool:
    return (
        datetime(2026, 12, 3, 14, 30, tzinfo=UTC)
        <= now
        < datetime(2026, 12, 3, 21, 0, tzinfo=UTC)
    )


class AlpacaRecorder(FakeRecorder):
    async def record_entry_signal_state(self, cid, *, account_ref, state):
        row = self.rows[cid]
        assert row.account_ref == account_ref
        if row.status != "planned":
            raise ValueError("entry signal state requires a planned entry")
        self.writes += 1
        # the journal column is JSON: anything not serialisable fails here
        row.meta = {**row.meta, "entry_ab": json.loads(json.dumps(state))}

    async def confirm_alpaca_absence(self, cid, *, account_ref):
        row = self.rows[cid]
        self.writes += 1
        row.status = "rejected"
        row.meta = {**row.meta, "no_order_proven": True}
        return row


def make_adapter(fake: AlpacaFake, clock) -> AlpacaPaperLimitAdapter:
    return AlpacaPaperLimitAdapter(
        fake, fake, account_ref="alpaca_paper:test", clock=clock
    )


__all__ = [
    "D",
    "EARLY",
    "LATE",
    "NIGHT",
    "POST",
    "PRE",
    "REGULAR",
    "SATURDAY",
    "AlpacaFake",
    "AlpacaRecorder",
    "make_adapter",
    "trigger_rules",
    "us_payload",
    "us_plan",
]

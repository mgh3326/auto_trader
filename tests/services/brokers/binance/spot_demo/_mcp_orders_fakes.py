"""Fakes for the hk 8701 Spot Demo MCP order service tests.

* ``FakeBinance`` is an ``httpx.MockTransport`` handler swapped under the REAL
  :class:`BinanceSpotDemoExecutionClient`, so its signing, host allowlist event
  hooks and request shapes all run. Any request that is not on
  ``demo-api.binance.com`` would already be refused by those hooks; the fake
  additionally records every request so tests can assert no other host was
  addressed.
* ``FakeLedger`` mirrors ``BinanceDemoLedgerService``'s state machine, the
  root-slot reservation, and — importantly — commit visibility: a row written
  through ``record_*`` is only in ``committed`` after ``scope.commit()``, while
  ``reserve_root_planned`` commits on its own (independent transaction), exactly
  like the real service.
"""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx

from app.core.binance_demo_lifecycle import OwnedPosition, is_e1
from app.services.brokers.binance.demo.errors import (
    BinanceDemoInvalidStateTransition,
)
from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
from app.services.brokers.binance.demo.ledger.repository import (
    RESERVATION_EXPOSURE_SLOT_TAKEN,
    RESERVATION_IDEMPOTENCY_COLLISION,
    RESERVATION_IDEMPOTENCY_IN_PROGRESS,
    RESERVATION_REPLAYED,
    RESERVATION_RESERVED,
    RootReservationResult,
)
from app.services.brokers.binance.demo.ledger.service import _ALLOWED_TRANSITIONS
from app.services.brokers.binance.spot_demo.execution_client import (
    BinanceSpotDemoExecutionClient,
)
from app.services.brokers.binance.spot_demo.mcp_orders import (
    METADATA_SOURCE,
    LedgerScope,
    SpotDemoOrderService,
)

BLOCKING = {"planned", "previewed", "validated", "submitted", "filled", "anomaly"}

BTC_INFO = {
    "symbol": "BTCUSDT",
    "status": "TRADING",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "isSpotTradingAllowed": True,
    "orderTypes": ["LIMIT", "MARKET"],
    "filters": [
        {
            "filterType": "PRICE_FILTER",
            "minPrice": "0.01",
            "maxPrice": "1000000.00",
            "tickSize": "0.01",
        },
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.00001",
            "maxQty": "9000",
            "stepSize": "0.00001",
        },
        {"filterType": "NOTIONAL", "minNotional": "5.00"},
    ],
}


def make_row(**kwargs: Any) -> SimpleNamespace:
    base = {
        "id": 0,
        "instrument_id": 1,
        "product": "spot",
        "venue_host": "demo-api.binance.com",
        "client_order_id": "x",
        "parent_client_order_id": None,
        "side": "BUY",
        "order_type": "LIMIT",
        "qty": Decimal("0.001"),
        "price": Decimal("50000"),
        "lifecycle_state": "planned",
        "updated_at": None,
        "broker_order_id": None,
        "anomaly_reason": None,
        "extra_metadata": {},
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class FakeLedger:
    def __init__(self) -> None:
        self._repo = self
        self.rows: dict[str, SimpleNamespace] = {}
        self.committed: dict[str, SimpleNamespace] = {}
        self.events: list[str] = []
        self._next_id = 1
        self.instruments: dict[int, SimpleNamespace] = {}

    # -- commit model ----------------------------------------------------
    def commit(self) -> None:
        self.events.append("commit")
        self.committed = {k: copy.deepcopy(v) for k, v in self.rows.items()}

    def rollback(self) -> None:
        self.events.append("rollback")
        self.rows = {k: copy.deepcopy(v) for k, v in self.committed.items()}

    def committed_state(self, cid: str) -> tuple[str, dict[str, Any]] | None:
        row = self.committed.get(cid)
        return None if row is None else (row.lifecycle_state, row.extra_metadata)

    def seed(self, row: SimpleNamespace) -> SimpleNamespace:
        row.id = self._next_id
        self._next_id += 1
        self.rows[row.client_order_id] = row
        self.commit()
        return row

    # -- service surface -------------------------------------------------
    async def get_by_client_order_id(
        self, cid: str, *, for_update: bool = False
    ) -> SimpleNamespace | None:
        return self.rows.get(cid)

    async def rows_with_instruments_by_ids(
        self, ids: list[int], for_update: bool = False
    ) -> dict[int, tuple[SimpleNamespace, SimpleNamespace | None]]:
        out = {}
        for row in self.rows.values():
            if row.id in ids:
                out[row.id] = (row, self.instruments.get(row.instrument_id))
        return out

    async def resolve_or_create_instrument(self, **kw: Any) -> int:
        for iid, inst in self.instruments.items():
            if inst.venue_symbol == kw["venue_symbol"]:
                return iid
        iid = len(self.instruments) + 1
        self.instruments[iid] = SimpleNamespace(
            venue_symbol=kw["venue_symbol"], base_asset=kw["base_asset"]
        )
        return iid

    async def list_recent(
        self, *, limit: int, lifecycle_state: str | None = None
    ) -> list[SimpleNamespace]:
        rows = [
            r
            for r in reversed(list(self.rows.values()))
            if lifecycle_state is None or r.lifecycle_state == lifecycle_state
        ]
        return rows[:limit]

    async def reserve_root_planned(self, **kw: Any) -> RootReservationResult:
        if before_claim := kw.get("before_claim"):
            await before_claim(self)
        cid = kw["client_order_id"]
        existing = self.rows.get(cid)
        if existing is not None:
            ident = (existing.extra_metadata or {}).get("idempotency")
            if ident != kw["idempotency_metadata"]:
                return RootReservationResult(
                    status=RESERVATION_IDEMPOTENCY_COLLISION, row=existing
                )
            terminal = existing.lifecycle_state in {
                "cancelled",
                "reconciled",
                "anomaly",
            }
            return RootReservationResult(
                status=RESERVATION_REPLAYED
                if terminal
                else RESERVATION_IDEMPOTENCY_IN_PROGRESS,
                row=existing,
            )
        roots = [
            r
            for r in self.rows.values()
            if r.parent_client_order_id is None and r.lifecycle_state in BLOCKING
        ]
        # hk 8707: the MCP surface's cap counts only MCP-tagged roots.
        scoped = [
            r
            for r in roots
            if (r.extra_metadata or {}).get("source") == "hk8701-binance-demo-mcp"
        ]
        if len(scoped) >= kw["global_open_root_cap"]:
            return RootReservationResult(
                status=RESERVATION_EXPOSURE_SLOT_TAKEN, reason="global_open_root_cap"
            )
        if any(r.instrument_id == kw["instrument_id"] for r in roots):
            return RootReservationResult(
                status=RESERVATION_EXPOSURE_SLOT_TAKEN, reason="instrument_open_root"
            )
        meta = dict(kw["extra_metadata"] or {})
        meta["idempotency"] = kw["idempotency_metadata"]
        row = make_row(
            instrument_id=kw["instrument_id"],
            client_order_id=cid,
            side=kw["side"],
            order_type=kw["order_type"],
            qty=kw["qty"],
            price=kw["price"],
            extra_metadata=meta,
        )
        self.seed(row)  # independent transaction: committed immediately
        self.events.append("reserved")
        return RootReservationResult(status=RESERVATION_RESERVED, row=row)

    async def e1_recovery_rows(self, *, older_than, now, fingerprint, limit):
        return [
            row
            for row in self.rows.values()
            if is_e1(row.extra_metadata)
            and row.extra_metadata.get("credential_fingerprint") == fingerprint
            and (
                (
                    row.lifecycle_state in {"planned", "previewed"}
                    and row.updated_at is not None
                    and row.updated_at <= older_than
                    and row.extra_metadata.get("send_state") == "claimed"
                )
                or (
                    row.lifecycle_state == "filled"
                    and row.side == "BUY"
                    and row.parent_client_order_id is None
                    and row.extra_metadata.get("dust_retry_at") is not None
                    and row.extra_metadata["dust_retry_at"] <= int(now.timestamp())
                )
            )
        ][:limit]

    async def update_state(
        self,
        row,
        *,
        new_state,
        now,
        broker_order_id=None,
        extra_metadata_merge,
        stamp_state=True,
    ):
        row.lifecycle_state = new_state
        row.updated_at = now
        if broker_order_id is not None:
            row.broker_order_id = broker_order_id
        row.extra_metadata.update(extra_metadata_merge)
        return row

    record_e1_partial_cancel = BinanceDemoLedgerService.record_e1_partial_cancel
    set_e1_dust_retry = BinanceDemoLedgerService.set_e1_dust_retry

    async def record_planned(self, **kw: Any) -> SimpleNamespace:
        if before_claim := kw.get("before_claim"):
            await before_claim(self)
        row = make_row(
            instrument_id=kw["instrument_id"],
            client_order_id=kw["client_order_id"],
            parent_client_order_id=kw.get("parent_client_order_id"),
            side=kw["side"],
            order_type=kw["order_type"],
            qty=kw["qty"],
            price=kw["price"],
            updated_at=kw["now"],
            extra_metadata=dict(kw.get("extra_metadata") or {}),
        )
        row.id = self._next_id
        self._next_id += 1
        self.rows[row.client_order_id] = row
        self.events.append("planned")
        return row

    def _transition(
        self,
        cid: str,
        new_state: str,
        broker_order_id: str | None = None,
        merge: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        row = self.rows.get(cid)
        if row is None:
            raise BinanceDemoInvalidStateTransition(f"no row {cid}")
        if new_state not in _ALLOWED_TRANSITIONS.get(row.lifecycle_state, frozenset()):
            raise BinanceDemoInvalidStateTransition(
                f"{row.lifecycle_state} -> {new_state}"
            )
        row.lifecycle_state = new_state
        if broker_order_id is not None:
            row.broker_order_id = broker_order_id
        if merge:
            row.extra_metadata = {**row.extra_metadata, **merge}
        self.events.append(new_state)
        return row

    async def record_previewed(self, *, client_order_id: str, now: Any, **kw: Any):
        row = self._transition(
            client_order_id, "previewed", merge=kw.get("extra_metadata_merge")
        )
        row.updated_at = now
        return row

    async def record_validated(self, *, client_order_id: str, now: Any, **kw: Any):
        return self._transition(
            client_order_id, "validated", merge=kw.get("extra_metadata_merge")
        )

    async def record_submitted(
        self, *, client_order_id: str, broker_order_id: str, now: Any, **kw: Any
    ):
        return self._transition(
            client_order_id,
            "submitted",
            broker_order_id=broker_order_id,
            merge=kw.get("extra_metadata_merge"),
        )

    async def record_filled(self, *, client_order_id: str, now: Any, **kw: Any):
        return self._transition(
            client_order_id, "filled", merge=kw.get("extra_metadata_merge")
        )

    async def record_closed(self, *, client_order_id: str, now: Any, **kw: Any):
        return self._transition(
            client_order_id, "closed", merge=kw.get("extra_metadata_merge")
        )

    async def open_spot_mcp_root(self, instrument_id):
        return next(
            (
                row
                for row in self.rows.values()
                if row.instrument_id == instrument_id
                and row.product == "spot"
                and row.extra_metadata.get("source") == METADATA_SOURCE
                and row.parent_client_order_id is None
                and row.lifecycle_state in BLOCKING
            ),
            None,
        )

    async def e1_position(self, *, symbol, account_ref, root_id, exclude_key=""):
        from app.core.binance_demo_ids import (
            e1_client_order_id,
        )

        root = self.rows.get(root_id)
        if (
            root is None
            or root.lifecycle_state != "filled"
            or not is_e1(root.extra_metadata)
        ):
            return None
        fingerprint = account_ref.split(":", 1)[1]
        if root.extra_metadata.get("credential_fingerprint") != fingerprint:
            return None
        settled = working = Decimal(0)
        for row in self.rows.values():
            if (
                row.parent_client_order_id != root_id
                or not is_e1(row.extra_metadata)
                or row.client_order_id == e1_client_order_id(exclude_key)
                or row.extra_metadata.get("credential_fingerprint") != fingerprint
            ):
                continue
            if row.lifecycle_state == "filled":
                settled += Decimal(row.extra_metadata["base_net_quantity"])
            elif row.lifecycle_state != "cancelled":
                working += row.qty
        return OwnedPosition(
            root_id,
            Decimal(root.extra_metadata["base_net_quantity"]),
            settled,
            working,
            bool(working),
            exit_price_ceiling=getattr(root, "exit_price_ceiling", None),
            exit_plan_id=getattr(root, "exit_plan_id", None),
        )

    settle_owned_root = BinanceDemoLedgerService.settle_owned_root

    async def record_cancelled(self, *, client_order_id: str, now: Any, **kw: Any):
        return self._transition(
            client_order_id,
            "cancelled",
            broker_order_id=kw.get("broker_order_id"),
            merge=kw.get("extra_metadata_merge"),
        )


@dataclass
class FakeBinance:
    """Spot Demo REST fake. ``post_mode`` controls the POST /order outcome."""

    ledger: FakeLedger | None = None
    post_mode: str = "ok"  # ok | timeout | http503 | reject | bad_body
    requests: list[httpx.Request] = field(default_factory=list)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    trades: list[dict[str, Any]] = field(default_factory=list)
    balances: dict[str, tuple[str, str]] = field(
        default_factory=lambda: {"USDT": ("100000", "0"), "BTC": ("1", "0")}
    )
    ticker: str = "50000"
    at_post: list[tuple[str, dict[str, Any]] | None] = field(default_factory=list)
    order_test_fails: bool = False

    def post_count(self) -> int:
        return sum(
            1
            for r in self.requests
            if r.method == "POST" and r.url.path == "/api/v3/order"
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method
        params = dict(request.url.params)
        if method == "GET" and path == "/api/v3/exchangeInfo":
            return httpx.Response(200, json={"symbols": [BTC_INFO]})
        if method == "GET" and path == "/api/v3/ticker/price":
            return httpx.Response(200, json={"symbol": "BTCUSDT", "price": self.ticker})
        if method == "GET" and path == "/api/v3/account":
            return httpx.Response(
                200,
                json={
                    "canTrade": True,
                    "balances": [
                        {"asset": a, "free": f, "locked": lk}
                        for a, (f, lk) in self.balances.items()
                    ],
                },
            )
        if method == "POST" and path == "/api/v3/order/test":
            if self.order_test_fails:
                return httpx.Response(
                    400, json={"code": -1013, "msg": "Filter failure"}
                )
            return httpx.Response(200, json={})
        if method == "POST" and path == "/api/v3/order":
            cid = params["newClientOrderId"]
            if self.ledger is not None:
                self.at_post.append(self.ledger.committed_state(cid))
            if self.post_mode == "timeout":
                raise httpx.ReadTimeout("simulated timeout", request=request)
            if self.post_mode == "http503":
                return httpx.Response(503, json={"code": -1007, "msg": "unknown"})
            if self.post_mode == "reject":
                return httpx.Response(400, json={"code": -2010, "msg": "insufficient"})
            if self.post_mode == "bad_body":
                return httpx.Response(200, content=b"not-json")
            order = {
                "symbol": "BTCUSDT",
                "orderId": 777 + len(self.orders),
                "clientOrderId": cid,
                "transactTime": 1,
                "price": params.get("price", "0"),
                "origQty": params["quantity"],
                "executedQty": "0",
                "cummulativeQuoteQty": "0",
                "status": "NEW",
                "timeInForce": params.get("timeInForce", "GTC"),
                "type": params["type"],
                "side": params["side"],
            }
            self.orders[cid] = dict(order)
            return httpx.Response(200, json=order)
        if method == "GET" and path == "/api/v3/order":
            cid = params["origClientOrderId"]
            if cid not in self.orders:
                return httpx.Response(
                    400, json={"code": -2013, "msg": "Order does not exist."}
                )
            return httpx.Response(200, json=self.orders[cid])
        if method == "DELETE" and path == "/api/v3/order":
            cid = params["origClientOrderId"]
            if cid not in self.orders:
                return httpx.Response(
                    400, json={"code": -2011, "msg": "Unknown order sent."}
                )
            order = self.orders[cid]
            if order["status"] in {"FILLED"}:
                return httpx.Response(
                    400, json={"code": -2011, "msg": "Unknown order sent."}
                )
            order["status"] = "CANCELED"
            return httpx.Response(200, json={**order, "origClientOrderId": cid})
        if method == "GET" and path == "/api/v3/myTrades":
            if "orderId" in params:
                return httpx.Response(
                    200,
                    json=[
                        t for t in self.trades if str(t["orderId"]) == params["orderId"]
                    ],
                )
            return httpx.Response(200, json=self.trades)
        if method == "GET" and path == "/api/v3/openOrders":
            open_orders = [
                o
                for o in self.orders.values()
                if o["status"] in {"NEW", "PARTIALLY_FILLED"}
            ]
            return httpx.Response(200, json=open_orders)
        return httpx.Response(
            404, json={"code": -1, "msg": f"unexpected {method} {path}"}
        )

    def mark_filled(
        self, cid: str, *, qty: str, price: str, commission_asset: str = "BTC"
    ) -> None:
        order = self.orders[cid]
        order["status"] = "FILLED"
        order["executedQty"] = qty
        order["cummulativeQuoteQty"] = str(Decimal(qty) * Decimal(price))
        self.trades.append(
            {
                "id": 9001 + len(self.trades),
                "symbol": order["symbol"],
                "orderId": order["orderId"],
                "price": price,
                "qty": qty,
                "commission": "0.0000001" if commission_asset == "BTC" else "0.01",
                "commissionAsset": commission_asset,
            }
        )


def build_client(monkeypatch: Any, fake: FakeBinance) -> BinanceSpotDemoExecutionClient:
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_KEY", "DUMMY_SPOT_DEMO_KEY")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_SECRET", "DUMMY_SPOT_DEMO_SECRET")
    monkeypatch.delenv("BINANCE_SPOT_DEMO_BASE_URL", raising=False)
    client = BinanceSpotDemoExecutionClient.from_env()
    # Keep the real client (signing + host hooks) but answer from the fake.
    client._client._transport = httpx.MockTransport(fake.handler)
    client._client._mounts = {}
    return client


def build_service(
    monkeypatch: Any,
    fake: FakeBinance,
    ledger: FakeLedger,
    clock: Any = None,
) -> SpotDemoOrderService:
    fake.ledger = ledger

    @asynccontextmanager
    async def scope():
        yield LedgerScope(
            ledger=ledger,
            commit=_acommit(ledger),
            rollback=_arollback(ledger),
            session=ledger,
        )

    return SpotDemoOrderService(
        client_factory=lambda: build_client(monkeypatch, fake),
        ledger_scope_factory=scope,
        clock=clock or (lambda: datetime(2026, 12, 11, 12, 0, tzinfo=UTC)),
    )


def _acommit(ledger: FakeLedger):
    async def commit() -> None:
        ledger.commit()

    return commit


def _arollback(ledger: FakeLedger):
    async def rollback() -> None:
        ledger.rollback()

    return rollback

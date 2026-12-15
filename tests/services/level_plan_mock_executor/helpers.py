"""Shared builders and fakes for the level-plan mock executor tests (hk 8211)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.level_plan_mock_executor import core
from app.services.level_plan_mock_executor.adapter import VenueRules
from app.services.level_plans import trigger_rules
from app.services.mock_strategy.crypto_brokers import FillEvidence
from app.services.mock_strategy.crypto_orders import MarketRules

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
D = Decimal

TRIGGER_PARAMS = {
    "quote_field": "best_ask",
    "comparison": "lte",
    "price": "100",
    "session": "crypto_24h",
    "venue": "BINANCE",
    "max_quote_age_seconds": "5",
}


def plan(**overrides) -> core.PlanView:
    base = {
        "plan_id": 11,
        "batch_id": 3,
        "scoring_run_id": "run-1",
        "market": "binance",
        "symbol": "ETHUSDT",
        "version": 4,
        "rule_version": "level-plan-v2-rule-1",
        "state": "active",
        "side": "buy",
        "account_type": "demo",
        "session": "crypto_24h",
        "venue": "BINANCE",
        "trigger_kind": trigger_rules.BUY_TRIGGER_KIND,
        "trigger_params": dict(TRIGGER_PARAMS),
        "price_method": trigger_rules.BUY_PRICE_METHOD,
        "price_lower": D("100"),
        "price_upper": D("101"),
        "quantity": D("2"),
        "target_price": D("110"),
        "stop_price": D("95"),
        "invalidation_price": D("90"),
        "expiry": NOW + timedelta(hours=6),
        "mock_only": True,
        "scoring_rank": 1,
    }
    return core.PlanView(**{**base, **overrides})


def quote(
    *, bid="99.5", ask="99.9", age=1, session="crypto_24h", venue="BINANCE", depth="50"
) -> trigger_rules.Quote:
    return trigger_rules.Quote(
        session=session,
        venue=venue,
        observed_at=NOW - timedelta(seconds=age),
        best_bid=D(bid),
        best_ask=D(ask),
        bid_depth=D(depth),
    )


def leg(
    kind: str,
    status: str,
    *,
    seq: int = 0,
    side: str | None = None,
    qty="2",
    price="100",
    filled="0",
    net=None,
    stop_cancel=False,
) -> core.LegView:
    return core.LegView(
        leg=kind,
        seq=seq,
        client_order_id=f"cid-{kind}{seq}",
        status=status,
        side=side or ("buy" if kind == "entry" else "sell"),
        qty=D(qty),
        price=D(price),
        filled_qty=D(filled),
        net_qty=None if net is None else D(net),
        stop_cancel=stop_cancel,
    )


# ----- fakes ------------------------------------------------------------------


class FakeVenue:
    """A tiny spot limit-order venue: orders, balances, a movable book."""

    def __init__(self, *, bid="99.5", ask="99.9"):
        self.bid, self.ask = D(bid), D(ask)
        self.orders: dict[str, dict] = {}
        self.sent: list[str] = []
        self.cancels: list[str] = []
        self.balances = {"USDT": D("100000"), "ETH": D("0")}
        self.fail_next_place: Exception | None = None
        self.hide_orders = False  # -2013 for everything (an order that never landed)
        self.counter = 0
        self.auto_fill = True  # a marketable limit fills at once

    def fill(self, cid: str, qty: Decimal | None = None) -> None:
        order = self.orders[cid]
        want = order["qty"] if qty is None else qty
        delta = want - order["filled"]
        order["filled"] = want
        order["status"] = "FILLED" if want == order["qty"] else "PARTIALLY_FILLED"
        base = order["symbol"].removesuffix("USDT")
        if order["side"] == "buy":
            self.balances["USDT"] -= delta * order["price"]
            self.balances[base] = self.balances.get(base, D("0")) + delta * D("0.999")
        else:
            self.balances[base] -= delta
            self.balances["USDT"] += delta * order["price"]


class FakeAdapter:
    venue = "binance_spot_demo"
    account_ref = "fp-test"
    quote_session = "crypto_24h"
    quote_venue = "BINANCE"

    def __init__(self, venue: FakeVenue, clock):
        self.v = venue
        self._clock = clock
        self.quote_calls = 0
        self.absent = False

    async def rules(self, symbol):
        return VenueRules(MarketRules(D("0.001"), D("0.001"), D("5")), D("0.01"))

    async def quote(self, symbol):
        self.quote_calls += 1
        return trigger_rules.Quote(
            session="crypto_24h",
            venue="BINANCE",
            observed_at=self._clock(),
            best_bid=self.v.bid,
            best_ask=self.v.ask,
            bid_depth=D("50"),
        )

    async def free_balance(self, asset):
        return self.v.balances.get(asset, D("0"))

    def _evidence(self, order) -> FillEvidence:
        filled = order["filled"]
        terminal = order["status"] in {"FILLED", "CANCELED"}
        held = None
        if order["side"] == "buy" and filled:
            held = filled * D("0.999")
        return FillEvidence(
            order["id"],
            order["status"],
            filled,
            order["price"] if filled else None,
            terminal,
            held,
        )

    async def place_limit(
        self, *, symbol, side, qty, price, client_order_id, confirm, strategy=None
    ):
        assert confirm is True
        if self.v.fail_next_place is not None:
            exc, self.v.fail_next_place = self.v.fail_next_place, None
            raise exc
        self.v.sent.append(client_order_id)
        self.v.counter += 1
        order = {
            "id": str(1000 + self.v.counter),
            "side": side,
            "qty": qty,
            "price": price,
            "filled": D("0"),
            "status": "NEW",
            "symbol": symbol,
        }
        self.v.orders[client_order_id] = order
        # a marketable limit fills at once
        if self.v.auto_fill and side == "buy" and self.v.ask <= price:
            self.v.fill(client_order_id)
        if self.v.auto_fill and side == "sell" and self.v.bid >= price:
            self.v.fill(client_order_id)
        return self._evidence(order)

    async def evidence(self, *, symbol, side, qty, price, client_order_id):
        order = self.v.orders.get(client_order_id)
        if order is None or self.v.hide_orders:
            raise BinanceDemoOrderNotFound("-2013")
        return self._evidence(order)

    async def cancel(self, *, symbol, client_order_id, confirm):
        assert confirm is True
        self.v.cancels.append(client_order_id)
        order = self.v.orders[client_order_id]
        if order["status"] in {"NEW", "PARTIALLY_FILLED"}:
            order["status"] = "CANCELED"

    async def confirm_absence(self, order, *, window_start, other_order_ids):
        return self.absent

    async def aclose(self):
        return None


class FakeRecorder:
    """In-memory stand-in for ``MockStrategyRecorder`` with the same CAS rules."""

    def __init__(self):
        self.rows: dict[str, SimpleNamespace] = {}
        self.lock_depth = 0
        self.writes = 0

    @asynccontextmanager
    async def account_lock(self, *, venue, account_ref):
        self.lock_depth += 1
        try:
            yield
        finally:
            self.lock_depth -= 1

    async def record(self, intent):
        existing = self.rows.get(intent.client_order_id)
        if existing is not None:
            return existing
        self.writes += 1
        row = SimpleNamespace(
            strategy_id=intent.strategy_id,
            venue=intent.venue,
            account_ref=intent.account_ref,
            episode_id=intent.episode_id,
            symbol=intent.symbol,
            side=intent.side,
            qty=intent.qty,
            client_order_id=intent.client_order_id,
            broker_order_id=None,
            status="planned",
            opened_at=None,
            entry_price=None,
            exit_price=None,
            meta=dict(intent.meta),
        )
        self.rows[intent.client_order_id] = row
        return row

    async def get(self, cid):
        return self.rows.get(cid)

    async def claim(self, cid, *, comparison_adopted=False, entry_dispatch=None):
        row = self.rows[cid]
        if row.status != "planned":
            return False
        self.writes += 1
        row.status = "sending"
        row.meta.update(entry_dispatch or {})
        if comparison_adopted:
            row.meta["comparison_adopted"] = True
        return True

    async def update(
        self,
        cid,
        *,
        status,
        broker_order_id=None,
        opened_at=None,
        entry_price=None,
        exit_price=None,
        meta=None,
        **_,
    ):
        self.writes += 1
        row = self.rows[cid]
        if row.status in {"closed", "canceled", "rejected"} and row.status != status:
            raise ValueError("terminal order cannot reopen")
        row.status = status
        if broker_order_id is not None:
            row.broker_order_id = broker_order_id
        if opened_at is not None and row.opened_at is None:
            row.opened_at = opened_at
        if entry_price is not None:
            row.entry_price = entry_price
        if exit_price is not None:
            row.exit_price = exit_price
        row.meta = {**row.meta, **(meta or {})}
        return row

    async def list_orders(self, *, venue, account_ref=None, strategy_id=None):
        return [
            row
            for row in self.rows.values()
            if row.venue == venue
            and (account_ref is None or row.account_ref == account_ref)
            and (strategy_id is None or row.strategy_id == strategy_id)
        ]

    async def list_level_plan_executor_orders(self, *, venue, account_ref, asof=None):
        # The runner-specific database reader enforces this scope in SQL. The
        # in-memory recorder keeps the same test rows and lets runner behavior
        # tests compare decisions independently of query compilation.
        return await self.list_orders(venue=venue, account_ref=account_ref)

    async def retire_planned_exit(self, cid, *, reason):
        row = self.rows[cid]
        if row.status != "planned":
            return False
        self.writes += 1
        row.status = "rejected"
        row.meta = {**row.meta, "no_order_sent": True, "retired_reason": reason}
        return True

    async def confirm_binance_spot_absence(self, cid, *, account_ref):
        row = self.rows[cid]
        self.writes += 1
        row.status = "rejected"
        row.meta = {**row.meta, "no_order_proven": True}
        return row


def batch_payload(*plans, batch_id=3, market="binance"):
    """A ``level-plans/v2`` payload carrying ``plans`` (core views)."""

    def row(p: core.PlanView) -> dict:
        return {
            "plan_id": p.plan_id,
            "batch_id": p.batch_id,
            "scoring_run_id": p.scoring_run_id,
            "plan_version": p.version,
            "symbol": p.symbol,
            "state": p.state,
            "side": p.side,
            "rule_version": p.rule_version,
            "account_type": p.account_type,
            "session": p.session,
            "venue": p.venue,
            "trigger": None
            if p.trigger_kind is None
            else {"kind": p.trigger_kind, "params": p.trigger_params},
            "order_price": None
            if p.price_method is None
            else {
                "method": p.price_method,
                "lower_bound": str(p.price_lower),
                "upper_bound": str(p.price_upper),
            },
            "quantity": None if p.quantity is None else str(p.quantity),
            "expiry": None if p.expiry is None else p.expiry.isoformat(),
            "invalidation_price": str(p.invalidation_price),
            "stop_price": str(p.stop_price),
            "sell_target_price": str(p.target_price),
            "mock_only": p.mock_only,
            "scoring_rank": p.scoring_rank,
        }

    return {
        "market": market,
        "batch_id": batch_id,
        "rules_version": "level-plan-v1",
        "plans": [row(p) for p in plans],
    }

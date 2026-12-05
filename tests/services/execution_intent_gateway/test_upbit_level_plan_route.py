"""The real issue route with in-memory journal and fake Upbit account reads."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.routers import execution_intent_gateway as route
from app.services.execution_intent_gateway.level_plan_funding import Held, reserved_book
from app.services.execution_intent_gateway.level_plan_issue_http import (
    IssueDeps,
    UpbitLiveIssueDeps,
    confirm_text,
)
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_upbit_level_plan,
)
from app.services.level_plans import trigger_rules
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.support import MemoryGatewayStore

REF = "upbit:upbit:" + "a" * 64
TOKEN = "route-test-token"


def upbit_row(**overrides):
    values = {
        "market": "upbit",
        "symbol": "KRW-BTC",
        "venue": "UPBIT",
        "session": "crypto_24h",
        "account_type": "live",
        "mock_only": False,
        "quantity": Decimal("0.01000000"),
        "price_lower": Decimal("100000000"),
        "price_upper": Decimal("102000000"),
        "invalidation_price": Decimal("94000000"),
    }
    values.update(overrides)
    return plan_row(**values)


def reduce_row(quantity=Decimal("0.01000000")):
    rule = trigger_rules.reduce_rule(
        market="upbit",
        session="crypto_24h",
        venue="UPBIT",
        target=Decimal("110000000"),
        stop=Decimal("97000000"),
        quantity=quantity,
        held_quantity=quantity,
    )
    return upbit_row(
        side="reduce",
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_method=rule.price_method,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
        price_params=rule.price_params,
        stop_price=Decimal("97000000"),
        sell_target_price=Decimal("110000000"),
        quantity=quantity,
    )


class Facts:
    def __init__(self, state="live"):
        self.state = state
        self.reads = []

    async def strategy_live(self, strategy, *, market):
        self.reads.append((strategy, market))
        if self.state == "unavailable":
            raise RuntimeError("registry unavailable")
        return self.state == "live"

    async def upbit_settled(self, intent, children):
        return {}


class Writer:
    def __init__(self, store):
        self.store = store
        self.stored = []

    async def store_intent(
        self, intent, *, now, quote_observed_at=None, quote_max_age_seconds=None
    ):
        self.stored.append(intent)
        self.store.intents[intent.intent_id] = snapshot_of_upbit_level_plan(intent)


class Client:
    def __init__(self, row, *, state="live", enabled=True):
        self.table = LevelTable(row)
        self.store = MemoryGatewayStore()
        self.source = FakeSource(self.table, self.store)
        self.writer = Writer(self.store)
        self.facts = Facts(state)
        self.cash = FakeCash()
        self.position_reads = 0
        self.enabled = enabled
        self.now = NOW
        self.lock = None
        app = create_app()
        app.dependency_overrides[route.get_level_plan_issue_deps] = self.deps
        self.http = TestClient(app)

    async def positions(self, symbol, position, sellable):
        self.position_reads += 1
        assert symbol == "KRW-BTC"
        return Decimal("0.01000000"), Decimal("0.00750000")

    def deps(self):
        return IssueDeps(
            source=self.source,
            evidence=FakeEvidence(),
            writer=self.writer,
            funding=make_funding(FakeCash()),
            cancel=None,
            account_ref=lambda: ACCOUNT,
            clock=lambda: self.now,
            upbit=UpbitLiveIssueDeps(
                funding=make_funding(self.cash, account="upbit_live", lock=self.lock),
                account_ref=lambda: REF,
                facts=self.facts,
                reduce_quantities=self.positions,
                enabled=lambda: self.enabled,
            ),
        )

    def issue(self, body=None):
        row = next(iter(self.table.rows.values()))
        return self.http.post(
            f"/execution-intents/level-plans/{row.plan_id}/versions/{row.plan_version}/intents",
            json=body or {},
            headers={
                "X-Execution-Intent-Gateway-Token": TOKEN,
                "X-Execution-Intent-Confirm": confirm_text(
                    row.plan_id, row.plan_version
                ),
            },
        )


@pytest.fixture(autouse=True)
def route_enabled(monkeypatch):
    from app.services import upbit_orderbook
    from app.services.brokers.upbit import client as upbit_client

    async def book(symbol):
        return {
            "market": symbol,
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"ask_price": "100000000"}],
        }

    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)

    async def chance(symbol):
        return {
            "market": {"id": symbol},
            "bid_fee": "0.0005",
            "maker_bid_fee": "0.0005",
        }

    monkeypatch.setattr(upbit_client, "order_chance", chance)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", TOKEN)
    monkeypatch.setattr(
        settings,
        "EXECUTION_INTENT_GATEWAY_TOKEN_HEADER",
        "X-Execution-Intent-Gateway-Token",
    )
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "true")


def test_issue_upbit_buy_and_repeat_the_same_trigger():
    client = Client(upbit_row())
    first = client.issue()
    second = client.issue()
    assert first.status_code == second.status_code == 200
    one = first.json()["intents"][0]
    two = second.json()["intents"][0]
    assert (one["status"], two["status"]) == ("issued", "existing")
    assert one["intent_id"] == two["intent_id"]
    assert one["max_quantity_decimal"] == "0.01000000"
    assert len(client.writer.stored) == 1
    intent = client.writer.stored[0]
    assert (
        intent.account,
        intent.level_plan.market,
        intent.level_plan.account_ref,
    ) == ("upbit_live", "upbit", REF)
    assert client.facts.reads == [("level_plan.level-plan-v1", "upbit")] * 2
    assert client.cash.reads == 1


def test_upbit_buy_binds_fresh_ask_and_reuses_the_first_price(monkeypatch):
    from app.services import upbit_orderbook

    calls = []

    async def book(symbol):
        calls.append(symbol)
        if len(calls) > 1:
            raise AssertionError("a replay must keep its stored price")
        return {
            "market": symbol,
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"ask_price": "99000000"}],
        }

    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)
    client = Client(upbit_row())
    first = client.issue().json()["intents"][0]
    replay = client.issue().json()["intents"][0]
    assert first["status"] == "issued" and replay["status"] == "existing"
    assert first["limit_price_krw"] == replay["limit_price_krw"] == 99_000_000
    assert client.writer.stored[0].limit_price_krw == 99_000_000
    assert calls == ["KRW-BTC"]


@pytest.mark.parametrize(
    ("ask", "expected"),
    [("99000999", 99_000_000), ("101000000", 100_000_000)],
)
def test_upbit_buy_uses_the_lower_tick_rounded_ask_or_plan(monkeypatch, ask, expected):
    from app.services import upbit_orderbook

    async def book(symbol):
        return {
            "market": symbol,
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"ask_price": ask}],
        }

    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)
    client = Client(upbit_row())
    entry = client.issue().json()["intents"][0]
    assert entry["status"] == "issued" and entry["limit_price_krw"] == expected


@pytest.mark.asyncio
async def test_selected_upbit_price_passes_the_existing_buy_preview(monkeypatch):
    from app.mcp_server.tooling import order_validation
    from app.services import upbit_orderbook
    from app.services.execution_intent_gateway.level_plan_issuer import _upbit_buy_quote

    async def book(symbol):
        return {
            "market": symbol,
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"ask_price": "99000000"}],
        }

    async def ask(*args, **kwargs):
        return 99_000_000.0

    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)
    monkeypatch.setattr(order_validation, "_fresh_best_ask_for_buy", ask)
    price, _ = await _upbit_buy_quote("KRW-BTC", limit=100_000_000, clock=lambda: NOW)
    assert price == 99_000_000
    result = await order_validation._preview_buy(
        symbol="KRW-BTC",
        order_type="limit",
        quantity=0.01,
        price=float(price),
        current_price=98_000_000.0,
        market_type="crypto",
    )
    assert "error" not in result


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"timestamp": int(NOW.timestamp() * 1000) - 5001}, "quote_stale"),
        ({"timestamp": int(NOW.timestamp() * 1000) + 1}, "quote_stale"),
        ({"market": "KRW-ETH"}, "quote_unavailable"),
        ({"orderbook_units": []}, "quote_unavailable"),
        ({"orderbook_units": [{"ask_price": "NaN"}]}, "quote_unavailable"),
    ],
)
def test_upbit_buy_refuses_unusable_quote(monkeypatch, change, reason):
    from app.services import upbit_orderbook

    async def book(symbol):
        return {
            "market": symbol,
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"ask_price": "99000000"}],
            **change,
        }

    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)
    client = Client(upbit_row())
    response = client.issue()
    assert response.json()["intents"][0]["reason"] == reason
    assert client.writer.stored == []


@pytest.mark.parametrize("leg", ["target", "stop"])
def test_upbit_live_refuses_pre_submit_without_storing(leg):
    client = Client(reduce_row())
    response = client.issue(
        {"delivery": "pre_submit", "legs": [{"leg": leg, "sellable": 9}]}
    )
    assert response.status_code == 200
    entry = response.json()["intents"][0]
    assert entry["status"] == "refused"
    assert entry["reason"] == "delivery_mode_unsupported"
    assert client.writer.stored == []
    assert client.position_reads == 0


def test_issue_trigger_target_uses_broker_sellable_decimal():
    client = Client(reduce_row())
    response = client.issue(
        {
            "delivery": "trigger",
            "legs": [
                {
                    "leg": "target",
                    "sellable": 9,
                    "quote": {
                        "session": "crypto_24h",
                        "venue": "UPBIT",
                        "observed_at": NOW.isoformat(),
                        "best_bid": "110000000",
                        "bid_depth": "0.01000000",
                    },
                }
            ],
        }
    )
    assert response.status_code == 200
    entry = response.json()["intents"][0]
    assert entry["status"] == "issued", entry
    assert entry["max_quantity_decimal"] == "0.00750000"
    assert client.writer.stored[0].side == "sell"
    # Holdings are read before and again after the prior-fill read.
    assert client.position_reads == 2 and client.cash.reads == 0


def test_issue_stop_leg_uses_the_trigger_quote_and_broker_sellable():
    client = Client(reduce_row())
    response = client.issue(
        {
            "delivery": "trigger",
            "legs": [
                {
                    "leg": "stop",
                    "quote": {
                        "session": "crypto_24h",
                        "venue": "UPBIT",
                        "observed_at": NOW.isoformat(),
                        "best_bid": "97000000",
                        "bid_depth": "0.00750000",
                    },
                }
            ],
        }
    )
    assert response.status_code == 200
    entry = response.json()["intents"][0]
    assert entry["status"] == "issued", entry
    assert entry["max_quantity_decimal"] == "0.00750000"
    assert client.writer.stored[0].side == "sell"
    # Holdings are read before and again after the prior-fill read.
    assert client.position_reads == 2 and client.cash.reads == 0


def test_upbit_stop_reissue_returns_first_trigger_price():
    client = Client(reduce_row())
    body = {
        "delivery": "trigger",
        "legs": [
            {
                "leg": "stop",
                "quote": {
                    "session": "crypto_24h",
                    "venue": "UPBIT",
                    "observed_at": NOW.isoformat(),
                    "best_bid": "97000000",
                    "bid_depth": "0.01000000",
                },
            }
        ],
    }
    first = client.issue(body).json()["intents"][0]
    body["legs"][0]["quote"]["best_bid"] = "96000000"
    replay = client.issue(body).json()["intents"][0]
    assert first["status"] == "issued"
    assert first["order_price"] == replay["order_price"] == 97_000_000
    assert replay["status"] == "existing"
    assert len(client.writer.stored) == 1


def test_large_upbit_reduce_issues_one_capped_leg_and_reports_remainder():
    from types import SimpleNamespace

    client = Client(reduce_row(quantity=Decimal("0.10000000")))

    async def positions(symbol, position, sellable):
        return Decimal("0.10000000"), Decimal("0.10000000")

    client.positions = positions
    body = {
        "delivery": "trigger",
        "legs": [
            {
                "leg": "target",
                "quote": {
                    "session": "crypto_24h",
                    "venue": "UPBIT",
                    "observed_at": NOW.isoformat(),
                    "best_bid": "110000000",
                    "bid_depth": "0.10000000",
                },
            }
        ],
    }
    first = client.issue(body).json()["intents"][0]
    assert first["status"] == "issued"
    assert first["max_quantity_decimal"] == "0.04545454"
    detail = {"reason": "cap_limited", "remaining_quantity_decimal": "0.05454546"}
    assert first["detail"] == detail
    replay = client.issue(body).json()["intents"][0]
    assert replay["status"] == "existing" and replay["detail"] == detail
    stored = client.writer.stored[0]
    assert stored.max_notional_krw <= 5_000_000

    snapshot = client.store.intents[stored.intent_id]

    class Reader:
        async def read_intent_journal(self, intent_id):
            assert intent_id == stored.intent_id
            return SimpleNamespace(intent=snapshot, children=[])

    class FillReader:
        async def read_fills(self, intent, children):
            return []

    class Orders:
        async def read_intent_orders(self, intent):
            return []

    client.http.app.dependency_overrides[route.get_gateway_reader] = lambda: Reader()
    client.http.app.dependency_overrides[route.get_fills_reader] = lambda: FillReader()
    client.http.app.dependency_overrides[route.get_upbit_store] = lambda: Orders()
    response = client.http.get(
        f"/execution-intents/intents/{stored.intent_id}",
        headers={"X-Execution-Intent-Gateway-Token": TOKEN},
    )
    assert response.status_code == 200
    assert response.json()["detail"] == detail


def test_stop_quote_is_rechecked_after_the_account_lock_wait():
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    client = Client(reduce_row())

    class Lock:
        @asynccontextmanager
        async def hold(self, account_ref):
            client.now = NOW + timedelta(seconds=6)

            async def check():
                return None

            yield SimpleNamespace(check=check)

    client.lock = Lock()
    response = client.issue(
        {
            "delivery": "trigger",
            "legs": [
                {
                    "leg": "stop",
                    "quote": {
                        "session": "crypto_24h",
                        "venue": "UPBIT",
                        "observed_at": NOW.isoformat(),
                        "best_bid": "97000000",
                        "bid_depth": "0.00750000",
                    },
                }
            ],
        }
    )
    entry = response.json()["intents"][0]
    assert entry["status"] == "refused" and entry["reason"] == "trigger_not_fired"
    assert client.writer.stored == []


@pytest.mark.parametrize(
    ("state", "enabled", "reason"),
    [
        ("paused", True, "strategy_not_live"),
        ("unavailable", True, "strategy_unavailable"),
        ("live", False, "upbit_live_disabled"),
    ],
)
def test_issue_refuses_without_storing_or_reading_broker(state, enabled, reason):
    client = Client(upbit_row(), state=state, enabled=enabled)
    response = client.issue()
    assert response.status_code == 200
    assert response.json()["intents"][0]["reason"] == reason
    assert client.writer.stored == []
    assert client.position_reads == client.cash.reads == 0


def test_issue_refuses_unknown_orderable_cash():
    client = Client(upbit_row())
    client.cash.error = "cash_field_missing"
    response = client.issue()
    assert response.status_code == 200
    assert response.json()["intents"][0]["reason"] == "cash_unknown"
    assert client.writer.stored == []


def test_upbit_buy_funds_the_fee_as_well_as_principal(monkeypatch):
    from app.services.brokers.upbit import client as upbit_client

    async def chance(symbol):
        return {
            "market": {"id": symbol},
            "bid_fee": "0.0005",
            "maker_bid_fee": "0.0005",
        }

    monkeypatch.setattr(upbit_client, "order_chance", chance)
    client = Client(upbit_row())
    client.cash.krw = 1_000_000
    response = client.issue()
    assert response.json()["intents"][0]["reason"] == "not_funded"
    assert client.writer.stored == []


def test_upbit_buy_accepts_cash_covering_exact_principal_and_fee():
    client = Client(upbit_row())
    client.cash.krw = 1_000_500
    entry = client.issue().json()["intents"][0]
    assert entry["status"] == "issued"
    assert client.writer.stored[0].max_notional_krw == 1_000_000


def test_upbit_fee_reserves_open_orders_by_their_own_market(monkeypatch):
    from app.services.brokers.upbit import client as upbit_client
    from app.services.execution_intent_gateway import level_plan_issuer

    async def chance(symbol):
        fee = "0.001" if symbol == "KRW-ETH" else "0.0005"
        return {"market": {"id": symbol}, "bid_fee": fee, "maker_bid_fee": fee}

    old_id = uuid4()

    async def reservations(*args, **kwargs):
        return reserved_book([Held(old_id, 500_000, "open", "KRW-ETH")])

    monkeypatch.setattr(upbit_client, "order_chance", chance)
    monkeypatch.setattr(level_plan_issuer, "reserved_for_account", reservations)
    client = Client(upbit_row())
    client.cash.krw = 1_500_999
    assert client.issue().json()["intents"][0]["reason"] == "not_funded"
    assert client.writer.stored == []
    client.cash.krw = 1_501_000
    assert client.issue().json()["intents"][0]["status"] == "issued"


@pytest.mark.parametrize("fee", [None, "NaN", "-0.1", "1.01"])
def test_unreadable_upbit_fee_does_not_fund_a_buy(monkeypatch, fee):
    from app.services.brokers.upbit import client as upbit_client

    async def chance(symbol):
        return {"market": {"id": symbol}, "bid_fee": fee, "maker_bid_fee": "0.0005"}

    monkeypatch.setattr(upbit_client, "order_chance", chance)
    client = Client(upbit_row())
    assert client.issue().json()["intents"][0]["reason"] == "cash_unknown"
    assert client.writer.stored == []


@pytest.mark.parametrize("crossing_intents", [False, True])
def test_cash_round_retains_holds_across_a_broker_balance_read(
    monkeypatch, crossing_intents
):
    from app.services.execution_intent_gateway import level_plan_issuer

    client = Client(upbit_row(quantity=Decimal("0.00500000")))
    client.cash.krw = 1_000_000
    old_id, new_id = uuid4(), uuid4()
    observations = []

    async def reservations(*args, **kwargs):
        observations.append(client.cash.reads)
        if client.cash.reads == 0:
            old_amount = 300_000 if crossing_intents else 600_000
            return reserved_book([Held(old_id, old_amount, "open", "KRW-BTC")])
        if crossing_intents:
            return reserved_book([Held(new_id, 300_000, "unsent", "KRW-BTC")])
        return reserved_book([Held(old_id, 0, "released", "KRW-BTC")])

    monkeypatch.setattr(level_plan_issuer, "reserved_for_account", reservations)
    response = client.issue()
    assert response.status_code == 200
    assert response.json()["intents"][0]["reason"] == "not_funded"
    assert client.writer.stored == []
    assert observations == [0, 1]


def test_upbit_reduce_rereads_holdings_after_prior_fills():
    client = Client(reduce_row(quantity=Decimal("0.02000000")))
    reads = []

    async def positions(symbol, position, sellable):
        # A sibling sell filled 0.005 after the first holdings read.
        reads.append(symbol)
        if len(reads) == 1:
            return Decimal("0.01000000"), Decimal("0.01000000")
        return Decimal("0.00500000"), Decimal("0.00500000")

    client.positions = positions
    body = {
        "delivery": "trigger",
        "legs": [
            {
                "leg": "target",
                "quote": {
                    "session": "crypto_24h",
                    "venue": "UPBIT",
                    "observed_at": NOW.isoformat(),
                    "best_bid": "110000000",
                    "bid_depth": "0.02000000",
                },
            }
        ],
    }
    issued = client.issue(body).json()["intents"][0]
    assert issued["status"] == "issued"
    assert len(reads) == 2
    assert Decimal(issued["max_quantity_decimal"]) <= Decimal("0.00500000")

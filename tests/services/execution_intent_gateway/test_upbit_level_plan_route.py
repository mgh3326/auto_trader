"""The real issue route with in-memory journal and fake Upbit account reads."""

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


def reduce_row():
    rule = trigger_rules.reduce_rule(
        market="upbit",
        session="crypto_24h",
        venue="UPBIT",
        target=Decimal("110000000"),
        stop=Decimal("97000000"),
        quantity=Decimal("0.01000000"),
        held_quantity=Decimal("0.01000000"),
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

    async def store_intent(self, intent, *, now):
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
            clock=lambda: NOW,
            upbit=UpbitLiveIssueDeps(
                funding=make_funding(self.cash, account="upbit_live"),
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


def test_issue_reduce_uses_broker_sellable_decimal():
    client = Client(reduce_row())
    response = client.issue(
        {"delivery": "pre_submit", "legs": [{"leg": "target", "sellable": 9}]}
    )
    assert response.status_code == 200
    entry = response.json()["intents"][0]
    assert entry["status"] == "issued", entry
    assert entry["max_quantity_decimal"] == "0.00750000"
    assert client.writer.stored[0].side == "sell"
    assert client.position_reads == 1 and client.cash.reads == 0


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
    assert client.position_reads == 1 and client.cash.reads == 0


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
            return reserved_book([Held(old_id, old_amount, "open")])
        if crossing_intents:
            return reserved_book([Held(new_id, 300_000, "unsent")])
        return reserved_book([Held(old_id, 0, "released")])

    monkeypatch.setattr(level_plan_issuer, "reserved_for_account", reservations)
    response = client.issue()
    assert response.status_code == 200
    assert response.json()["intents"][0]["reason"] == "not_funded"
    assert client.writer.stored == []
    assert observations == [0, 1]

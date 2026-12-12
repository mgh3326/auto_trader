"""Exercise Alpaca v3 issuance and the real limit adapter without network I/O."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.schemas.execution_intent import SubmitChild
from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
    AlpacaPaperEvidence,
    AlpacaPaperPath,
    intent_account_ref,
)
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.level_plan_issue_http import (
    AlpacaPaperIssueDeps,
)
from app.services.execution_intent_gateway.level_plan_issuer import submit_key
from app.services.execution_intent_gateway.plan_binding import snapshot_of_level_plan
from app.services.execution_intent_gateway.query import build_reconciliation
from app.services.level_plans.trigger_rules import reduce_rule
from tests.services.execution_intent_gateway.level_plan_support import (
    FakeCash,
    make_funding,
)
from tests.services.execution_intent_gateway.test_level_plan_toss_issuance import (
    NOW_TOSS,
    Harness,
    toss_row,
)
from tests.services.execution_intent_gateway.test_level_plan_toss_route import (
    Client,
)
from tests.services.execution_intent_gateway.test_level_plan_toss_route import (
    _route_on as _alpaca_route_on,
)
from tests.services.level_plan_mock_executor.alpaca_helpers import (
    POST,
    PRE,
    REGULAR,
    AlpacaFake,
    make_adapter,
)

pytestmark = pytest.mark.unit
ACCOUNT = intent_account_ref("alpaca_paper:test")
_route_on = _alpaca_route_on


class PaperClient(Client):
    def __init__(self, harness, *, cash, owned=0):
        super().__init__(harness)
        self.cash = FakeCash(cash, read_at=NOW_TOSS)
        self.owned = owned

    def deps(self):
        async def account_ref():
            return ACCOUNT

        async def shares(strategy, symbol, position, sellable):
            assert strategy.endswith(".e1_alpaca")
            return self.owned, self.owned

        return replace(
            super().deps(),
            alpaca=AlpacaPaperIssueDeps(
                funding=make_funding(self.cash, account="alpaca_paper"),
                account_ref=account_ref,
                facts=self.harness.toss,
                reduce_quantities=shares,
            ),
        )


@pytest.mark.parametrize(
    ("cash", "changes", "reason"),
    [
        (200_000, {}, None),
        (100_000, {}, "not_funded"),
        (200_000, {"quantity": Decimal("1.5")}, "quantity_not_whole"),
        (200_000, {"valid_until": NOW_TOSS}, "row_expired"),
        (200_000, {"session": "us_pre"}, "session_closed"),
    ],
)
def test_mock_us_issues_on_real_loopback_route(_route_on, cash, changes, reason):
    harness = Harness(toss_row(mock_only=True, account_type="mock", **changes))
    client = PaperClient(harness, cash=cash)
    (result,) = client.issue().json()["intents"]
    assert result.get("reason") == reason
    if reason is None:
        (intent,) = harness.writer.stored
        assert intent.account == "alpaca_paper"
        assert intent.strategy.endswith(".e1_alpaca")
        assert intent.limit_price_krw == 14950
        assert intent.max_quantity == 7
        assert harness.toss.strategy_reads == [(intent.strategy, "us")]
        (duplicate,) = client.issue().json()["intents"]
        assert duplicate["status"] == "existing"
        assert duplicate["intent_id"] == result["intent_id"]
    else:
        assert not harness.writer.stored


@pytest.mark.parametrize("leg", ["target", "stop"])
def test_us_reduce_uses_verified_inventory_and_dollar_prices(_route_on, leg):
    rule = reduce_rule(
        market="us",
        venue="US",
        session="us_regular",
        target=Decimal("156.50"),
        stop=Decimal("149.00"),
        quantity=Decimal(7),
        held_quantity=Decimal(7),
    )
    row = toss_row(
        side="reduce",
        mock_only=True,
        account_type="mock",
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_method=rule.price_method,
        price_params=rule.price_params,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
        stop_price=Decimal("149.00"),
        sell_target_price=Decimal("156.50"),
        quantity=rule.quantity,
    )
    harness = Harness(row)
    client = PaperClient(harness, cash=0, owned=5)
    body = {"delivery": "pre_submit", "legs": [{"leg": leg}]}
    if leg == "stop":
        body["legs"][0]["quote"] = {
            "session": "us_regular",
            "venue": "US",
            "observed_at": NOW_TOSS.isoformat(),
            "best_bid": "148.95",
        }
    (result,) = client.issue(body).json()["intents"]
    assert result["status"] == "issued", result
    assert result["max_quantity"] == 5
    assert result["order_price"] == (15650 if leg == "target" else 14895)
    assert client.cash.reads == 0


def test_latest_plan_and_paper_registry_refusals(_route_on):
    old = toss_row(mock_only=True, account_type="mock")
    newer = replace(old, plan_id=90002, plan_version=old.plan_version + 1)
    harness = Harness(old, newer)
    client = PaperClient(harness, cash=200_000)
    (stale,) = client.issue(plan_id=old.plan_id).json()["intents"]
    assert stale["reason"] == "plan_version_stale"
    harness.toss.live = False
    (disabled,) = client.issue(plan_id=newer.plan_id).json()["intents"]
    assert disabled["reason"] == "strategy_not_live"
    assert not harness.writer.stored


class Journal:
    def __init__(self):
        self.rows = {}

    @asynccontextmanager
    async def account_lock(self, **key):
        assert key == {"venue": "alpaca_paper", "account_ref": "alpaca_paper:test"}
        yield

    async def get(self, cid, *, read_only=False):
        return self.rows.get(cid)

    async def list_orders(self, **filters):
        return [
            row
            for row in self.rows.values()
            if all(getattr(row, key) == value for key, value in filters.items())
        ]

    async def record(self, order):
        return self.rows.setdefault(
            order.client_order_id,
            SimpleNamespace(
                **vars(order),
                status="planned",
                broker_order_id=None,
            ),
        )

    async def claim(self, cid):
        row = self.rows[cid]
        if row.status != "planned":
            return False
        row.status = "sending"
        return True

    async def update(self, cid, *, status, broker_order_id=None, meta=None):
        row = self.rows[cid]
        row.status = status
        if broker_order_id is not None:
            row.broker_order_id = broker_order_id
        row.meta.update(meta or {})


def build_path(fake, monkeypatch):
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)
    journal = Journal()

    @asynccontextmanager
    async def fake_adapter(*, read_only):
        yield make_adapter(fake, lambda: fake.now)

    return AlpacaPaperPath(
        journal, adapter_factory=fake_adapter, clock=lambda: fake.now
    )


def issued(_route_on):
    harness = Harness(toss_row(mock_only=True, account_type="mock"))
    client = PaperClient(harness, cash=200_000)
    assert client.issue().json()["intents"][0]["status"] == "issued"
    return snapshot_of_level_plan(harness.writer.stored[0])


@pytest.mark.parametrize(
    ("now", "plan_session", "extended"),
    [
        (PRE, "us_pre", True),
        (REGULAR, "us_regular", None),
        (POST, "us_post", True),
    ],
)
@pytest.mark.asyncio
async def test_send_uses_the_shared_limit_adapter(
    _route_on, monkeypatch, now, plan_session, extended
):
    fake = AlpacaFake(now=now, bid="149.00", ask="149.25")
    path = build_path(fake, monkeypatch)
    intent = replace(
        issued(_route_on),
        plan_session=plan_session,
        expires_at=now + timedelta(minutes=5),
    )
    request = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=submit_key(intent.intent_id),
        quantity=intent.max_quantity,
        limit_price_krw=intent.limit_price_krw,
    )
    out = await path.submit(intent, request)
    assert out.accepted
    (order,) = fake.submitted
    assert (order.type, order.time_in_force, order.extended_hours) == (
        "limit",
        "day",
        extended,
    )
    assert order.qty == Decimal(7)


@pytest.mark.asyncio
async def test_lost_post_reply_is_reconciled_by_lookup_without_another_post(
    _route_on, monkeypatch
):
    class LostReply(AlpacaFake):
        async def submit_order(self, request):
            await super().submit_order(request)
            raise TimeoutError

    fake = LostReply(now=REGULAR, bid="149.00", ask="149.25")
    path = build_path(fake, monkeypatch)
    intent = replace(issued(_route_on), expires_at=REGULAR + timedelta(minutes=5))
    key = submit_key(intent.intent_id)
    request = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=key,
        quantity=intent.max_quantity,
        limit_price_krw=intent.limit_price_krw,
    )
    assert not (await path.submit(intent, request)).accepted
    child = ChildSnapshot(
        child_id=42,
        idempotency_key=key,
        action="submit",
        state=ChildState.UNCERTAIN,
        target_idempotency_key=None,
        quantity=request.quantity,
        created_at=REGULAR,
        limit_price_krw=request.limit_price_krw,
        broker_order_id=None,
        request_digest="test",
        refusal_reason=None,
        result=None,
    )
    reading = await AlpacaPaperEvidence(path, None, refresh=True).read(intent, [child])
    result = build_reconciliation([child], reading)
    assert result.reconciled and result.filled_qty == request.quantity
    assert len(fake.submitted) == 1


def test_loopback_child_and_fills_replay_a_received_broker_frame_without_resend(
    _route_on, monkeypatch
):
    from httpx import Response

    from app.routers import execution_intent_gateway as route
    from app.services.brokers.alpaca.config import AlpacaPaperSettings
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from app.services.level_plan_mock_executor.alpaca_adapter import (
        AlpacaPaperLimitAdapter,
    )
    from app.services.mock_strategy.us_broker import UsPaperBroker
    from tests.services.execution_intent_gateway.support import FakeKillSwitch
    from tests.services.execution_intent_gateway.test_level_plan_toss_route import (
        CONFIRM_HEADER,
        TOKEN,
        TOKEN_HEADER,
    )

    broker_id = "0abc1234-5678-4abc-8def-123456789abc"

    class RecordedTransport:
        def __init__(self):
            self.submitted = []
            self.lookups = 0

        async def request(self, method, path, **kwargs):
            match method, path:
                case "GET", "/v2/account":
                    return Response(
                        200,
                        json={
                            "id": "paper-test",
                            "account_number": "number-test",
                            "cash": "10000",
                            "buying_power": "10000",
                            "portfolio_value": "10000",
                            "status": "ACTIVE",
                            "trading_blocked": False,
                            "account_blocked": False,
                        },
                    )
                case "GET", "/v2/clock":
                    return Response(
                        200, json={"timestamp": NOW_TOSS.isoformat(), "is_open": True}
                    )
                case "GET", "/v2/positions/AAPL":
                    if self.lookups:
                        return Response(
                            200,
                            json={
                                "asset_id": "asset-1",
                                "symbol": "AAPL",
                                "side": "long",
                                "qty": "7",
                                "qty_available": "7",
                                "avg_entry_price": "149.50",
                            },
                        )
                    return Response(404)
                case "GET", "/v2/assets/AAPL":
                    return Response(
                        200,
                        json={
                            "id": "asset-1",
                            "symbol": "AAPL",
                            "status": "active",
                            "tradable": True,
                        },
                    )
                case "GET", "/v2/orders":
                    return Response(200, json=[])
                case "POST", "/v2/orders":
                    self.submitted.append(kwargs["json"])
                    return Response(504)
                case "GET", "/v2/orders:by_client_order_id":
                    self.lookups += 1
                    (order,) = self.submitted
                    assert (
                        kwargs["params"]["client_order_id"] == order["client_order_id"]
                    )
                    return Response(
                        200,
                        json={
                            **order,
                            "id": broker_id,
                            "status": "filled",
                            "filled_qty": "7",
                            "filled_avg_price": "149.50",
                            "submitted_at": NOW_TOSS.isoformat(),
                        },
                    )
                case "GET", "/v2/account/activities/FILL":
                    return Response(
                        200,
                        json=[
                            {
                                "id": "fill-1",
                                "activity_type": "FILL",
                                "symbol": "AAPL",
                                "qty": "7",
                                "price": "149.50",
                                "side": "buy",
                                "order_id": broker_id,
                                "transaction_time": NOW_TOSS.isoformat(),
                            }
                        ],
                    )
                case _:
                    raise AssertionError((method, path))

    class Guard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            assert intent.account == "alpaca_paper" and action == "submit"
            yield None

    fake = AlpacaFake(now=NOW_TOSS, bid="149.00", ask="149.25")
    transport = RecordedTransport()
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)

    @asynccontextmanager
    async def recorded_adapter(*, read_only):
        broker = UsPaperBroker(
            settings=AlpacaPaperSettings(
                api_key="fixture-key",
                api_secret="fixture-secret",
                expected_account_id_suffix="test",
                expected_account_number_suffix="test",
            ),
            transport=transport,
            read_only=read_only,
        )
        yield AlpacaPaperLimitAdapter(
            broker, fake, account_ref="alpaca_paper:test", clock=lambda: fake.now
        )

    path = AlpacaPaperPath(
        Journal(), adapter_factory=recorded_adapter, clock=lambda: fake.now
    )
    harness = Harness(toss_row(mock_only=True, account_type="mock"))
    client = PaperClient(harness, cash=200_000)
    gateway = IntentGateway(
        store=harness.store,
        forwarders={"alpaca_paper": path},
        kill_switch=FakeKillSwitch(),
        plan_guard=Guard(),
        clock=lambda: fake.now,
    )

    def issue_deps():
        deps = client.deps()
        return replace(
            deps,
            evidence=AlpacaPaperEvidence(path, harness.evidence, refresh=True),
            alpaca=replace(deps.alpaca, reduce_quantities=path.reduce_quantities),
        )

    monkeypatch.setattr(route, "get_alpaca_paper_path", lambda: path)
    client.app.dependency_overrides[route.get_intent_gateway] = lambda: gateway
    client.app.dependency_overrides[route.get_gateway_reader] = lambda: harness.store
    client.app.dependency_overrides[route.get_level_plan_issue_deps] = issue_deps
    (intent,) = client.issue().json()["intents"]
    body = {
        "action": "submit",
        "intent_id": intent["intent_id"],
        "idempotency_key": intent["journal_key"],
        "quantity": intent["max_quantity"],
        "limit_price_krw": intent["limit_price_krw"],
    }
    auth = {TOKEN_HEADER: TOKEN}
    denied = client.http.post("/execution-intents/children", json=body, headers=auth)
    assert denied.json()["reason"] == "confirm_required"
    assert not transport.submitted
    headers = {**auth, CONFIRM_HEADER: intent["journal_key"]}
    for _ in range(2):
        response = client.http.post(
            "/execution-intents/children", json=body, headers=headers
        )
        assert response.json()["status"] == "uncertain", response.json()["result"]
    query_path = f"/execution-intents/intents/{intent['intent_id']}"
    query = client.http.get(query_path, headers=auth)
    assert query.status_code == 200 and query.json()["reconciled"] is False, query.text
    fills = client.http.get(f"{query_path}/fills", headers=auth)
    assert fills.status_code == 200 and fills.json()["orders"] == [], fills.text
    assert transport.lookups == 0

    rule = reduce_rule(
        market="us",
        venue="US",
        session="us_regular",
        target=Decimal("156.50"),
        stop=Decimal("149.00"),
        quantity=Decimal(7),
        held_quantity=Decimal(7),
    )
    reduce_row = toss_row(
        plan_id=90002,
        plan_version=harness.table.rows[90001].plan_version + 1,
        side="reduce",
        mock_only=True,
        account_type="mock",
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_method=rule.price_method,
        price_params=rule.price_params,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
        stop_price=Decimal("149.00"),
        sell_target_price=Decimal("156.50"),
        quantity=rule.quantity,
    )
    harness.table.rows[reduce_row.plan_id] = reduce_row
    (target,) = client.issue(
        {"delivery": "pre_submit", "legs": [{"leg": "target"}]},
        plan_id=reduce_row.plan_id,
    ).json()["intents"]
    assert target["status"] == "issued" and target["max_quantity"] == 7, target
    assert transport.lookups == 1

    fills = client.http.get(f"{query_path}/fills", headers=auth)
    assert fills.status_code == 200, fills.text
    (order,) = fills.json()["orders"]
    (fill,) = order["fills"]
    assert order["cumulative_qty"] == fill["qty"] == 7
    assert order["broker_order_id"] == broker_id
    assert fill["price"] == "149.50"
    query = client.http.get(query_path, headers=auth)
    assert query.status_code == 200, query.text
    assert query.json()["reconciled"], query.text
    assert query.json()["view"]["filled_qty"] == 7
    assert transport.lookups == 1
    assert len(transport.submitted) == 1


def _submit_child(intent):
    return SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=submit_key(intent.intent_id),
        quantity=intent.max_quantity,
        limit_price_krw=intent.limit_price_krw,
    )


def _lost_child(intent, state=ChildState.UNCERTAIN):
    req = _submit_child(intent)
    return ChildSnapshot(
        child_id=42,
        idempotency_key=req.idempotency_key,
        action="submit",
        state=state,
        target_idempotency_key=None,
        quantity=req.quantity,
        created_at=REGULAR,
        limit_price_krw=req.limit_price_krw,
        broker_order_id=None,
        request_digest="test",
        refusal_reason=None,
        result=None,
    )


@pytest.mark.parametrize("failure", ["gate", "account_lock"])
@pytest.mark.asyncio
async def test_failure_before_claim_proves_no_post(_route_on, monkeypatch, failure):
    from app.services.mock_strategy.us_broker import require_enabled

    fake = AlpacaFake(now=REGULAR, bid="149.00", ask="149.25")
    path = build_path(fake, monkeypatch)
    intent = replace(issued(_route_on), expires_at=REGULAR + timedelta(minutes=5))
    if failure == "gate":
        monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", False)

        @asynccontextmanager
        async def disabled(*, read_only):
            require_enabled()
            yield None

        path._adapter_factory = disabled
    else:

        @asynccontextmanager
        async def busy(**key):
            raise ValueError("paper strategy account already in use")
            yield

        path._recorder.account_lock = busy
    result = await path.submit(intent, _submit_child(intent))
    assert result.not_sent_reason == "lower_guard_refused"
    assert not path._recorder.rows and not fake.submitted


@pytest.mark.parametrize("failure", ["invalidation", "short"])
@pytest.mark.asyncio
async def test_e1_buy_refuses_invalidation_and_other_strategy_short(
    _route_on, monkeypatch, failure
):
    fake = AlpacaFake(
        now=REGULAR,
        bid="140.50" if failure == "invalidation" else "149.00",
        ask="141.00" if failure == "invalidation" else "149.25",
    )
    if failure == "short":
        fake.positions["AAPL"] = Decimal("-7")
    path = build_path(fake, monkeypatch)
    intent = replace(issued(_route_on), expires_at=REGULAR + timedelta(minutes=5))
    result = await path.submit(intent, _submit_child(intent))
    assert result.not_sent_reason == "lower_guard_refused"
    assert not path._recorder.rows and not fake.submitted


@pytest.mark.parametrize("working", [True, False])
@pytest.mark.asyncio
async def test_recovered_alpaca_order_is_cancellable_or_terminal(
    _route_on, monkeypatch, working
):
    from app.schemas.execution_intent import CancelChild
    from app.services.execution_intent_gateway.decisions import decide
    from app.services.execution_intent_gateway.level_plan_issuer import (
        LevelPlanRefused,
        _mock_prior_filled,
    )
    from app.services.execution_intent_gateway.level_plan_source import PriorIntent

    class LostReply(AlpacaFake):
        async def submit_order(self, request):
            await super().submit_order(request)
            raise TimeoutError

    fake = LostReply(now=REGULAR, bid="149.00", ask="149.25")
    fake.auto_fill = not working
    path = build_path(fake, monkeypatch)
    intent = replace(issued(_route_on), expires_at=REGULAR + timedelta(minutes=5))
    assert not (await path.submit(intent, _submit_child(intent))).accepted
    child = _lost_child(intent)
    paper = AlpacaPaperEvidence(path, None, refresh=True)
    await paper.read(intent, [child])
    prior = PriorIntent(
        intent=intent, children=(child,), batch_session_date=toss_row().session_date
    )
    cancels = []

    async def cancel(req):
        cancels.append(req)
        return SimpleNamespace(status="accepted")

    if not working:
        assert (
            await _mock_prior_filled(
                paper, [prior], row=toss_row(), reduce=False, cancel=cancel
            )
            == 7
        )
        assert not cancels
        return

    with pytest.raises(LevelPlanRefused, match="prior_order_working"):
        await _mock_prior_filled(
            paper, [prior], row=toss_row(), reduce=False, cancel=cancel
        )
    (request,) = cancels
    assert isinstance(request, CancelChild)

    class PaperRowReader:
        async def scalar(self, statement):
            (row,) = path._recorder.rows.values()
            return row

    from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
        paper_cancel_children,
    )

    projected = await paper_cancel_children(PaperRowReader(), intent, [child])
    decision = decide(
        request,
        intent=intent,
        children=projected,
        now=REGULAR,
        kill_mode=None,
        forwarder_accounts=frozenset({"alpaca_paper"}),
    )
    assert decision.target_broker_order_id == "ord-1"
    assert (await path.cancel(intent, request, broker_order_id="ord-1")).accepted
    assert not child.broker_order_id and child.state is ChildState.UNCERTAIN
    assert len(fake.submitted) == len(fake.cancels) == 1


@pytest.mark.parametrize(
    ("refresh", "stale"), [(False, True), (True, False), (True, True)]
)
@pytest.mark.asyncio
async def test_missing_claim_recovery_checks_again_under_dispatch_lock(
    _route_on, monkeypatch, refresh, stale
):
    from app.services.execution_intent_gateway import alpaca_paper_forwarder as paper
    from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore

    fake = AlpacaFake(now=REGULAR)
    path = build_path(fake, monkeypatch)
    intent = issued(_route_on)
    child = replace(
        _lost_child(intent, ChildState.SENDING),
        created_at=REGULAR - timedelta(minutes=2) if stale else REGULAR,
    )
    events = []

    @asynccontextmanager
    async def fake_db():
        events.append("transaction")
        yield object()
        events.append("unlock")

    async def lock(*args):
        events.append("lock")

    async def finish(self, child_id, **outcome):
        assert child_id == child.child_id
        assert outcome["state"] is ChildState.NOT_SENT
        events.append("fence")
        return True

    path._sessions = fake_db
    monkeypatch.setattr(paper, "lock_plan_row", lock, raising=False)
    monkeypatch.setattr(SqlAlchemyGatewayStore, "finish", finish)
    evidence = await AlpacaPaperEvidence(path, None, refresh=refresh).read(
        intent, [child]
    )
    if not (refresh and stale):
        assert not events
        assert not build_reconciliation([child], evidence).reconciled
        return
    assert events == ["transaction", "lock", "fence", "unlock"]
    assert build_reconciliation([child], evidence).reconciled
    assert not fake.submitted


@pytest.mark.asyncio
async def test_delayed_sender_replays_fenced_child_without_post(_route_on, monkeypatch):
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from tests.services.execution_intent_gateway.support import (
        FakeKillSwitch,
        MemoryGatewayStore,
    )

    fake = AlpacaFake(now=REGULAR, bid="149.00", ask="149.25")
    path = build_path(fake, monkeypatch)
    intent = replace(issued(_route_on), expires_at=REGULAR + timedelta(minutes=5))
    request = _submit_child(intent)
    store = MemoryGatewayStore()
    store.intents[intent.intent_id] = intent

    class Guard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            child = store.child(request.idempotency_key)
            await store.finish(
                child.child_id,
                state=ChildState.NOT_SENT,
                broker_order_id=None,
                result={"reason": "paper_claim_missing"},
                now=REGULAR,
                refusal_reason="lower_guard_refused",
            )
            yield None

    gateway = IntentGateway(
        store=store,
        forwarders={"alpaca_paper": path},
        kill_switch=FakeKillSwitch(),
        plan_guard=Guard(),
        clock=lambda: REGULAR,
    )
    outcome = await gateway.handle(request, confirm=True)
    assert outcome.status == "refused" and outcome.replayed
    assert not fake.submitted and not path._recorder.rows

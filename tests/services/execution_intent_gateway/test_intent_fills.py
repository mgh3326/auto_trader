"""ROB-1461: committed fill projection and the loopback HTTP contract."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.models.execution_ledger import ExecutionLedger
from app.routers import execution_intent_gateway as route
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.query import intent_fill_orders
from tests.services.execution_intent_gateway.support import (
    NOW,
    MemoryGatewayStore,
    intent_snapshot,
)


def _submit(key, order_id):
    return ChildSnapshot(
        1,
        key,
        "digest",
        "submit",
        None,
        10,
        70000,
        ChildState.ACCEPTED,
        None,
        order_id,
        None,
        NOW,
    )


def fill(row_id=1, order_id="00123", **changes):
    values = {
        "id": row_id,
        "broker": "kis",
        "account_mode": "mock",
        "venue": "krx",
        "instrument_type": "equity_kr",
        "symbol": "005930",
        "raw_symbol": "005930",
        "side": "buy",
        "broker_order_id": order_id,
        "fill_seq": row_id,
        "filled_qty": Decimal("2"),
        "filled_price": Decimal("70000.12500000"),
        "filled_notional": Decimal("140000"),
        "currency": "KRW",
        "source": "websocket",
        "filled_at": NOW,
        "created_at": NOW + timedelta(seconds=1),
        "quarantined_at": None,
        "raw_payload_json": {"account_no": "12345678901"},
    }
    return ExecutionLedger(**(values | changes))


def children():
    return [replace(_submit("own-order-01", "000123"), created_at=NOW)]


def test_only_journaled_order_days_and_effective_rows_are_projected():
    rows = [
        fill(1),
        fill(2, filled_qty=Decimal("3")),
        fill(3, "999"),
        fill(4, filled_at=NOW - timedelta(days=1)),
        fill(5, quarantined_at=NOW),
    ]
    orders = intent_fill_orders(children(), rows)
    assert len(orders) == 1
    order = orders[0]
    assert order["broker_order_id"] == "000123"
    assert order["cumulative_qty"] == sum(f["qty"] for f in order["fills"]) == 5
    assert [f["fill_id"] for f in order["fills"]] == ["1", "2"]
    assert order["fills"][0] == {
        "fill_id": "1",
        "side": "buy",
        "qty": 2,
        "price": "70000.12500000",
        "filled_at": NOW.isoformat(),
        "committed_at": (NOW + timedelta(seconds=1)).isoformat(),
    }


def test_authority_supersedes_websocket_but_another_day_does_not():
    rows = [fill(1), fill(2, source="reconciler", filled_qty=Decimal("4"))]
    order = intent_fill_orders(children(), rows)[0]
    assert [f["fill_id"] for f in order["fills"]] == ["2"]
    assert order["cumulative_qty"] == 4
    rows[1].filled_at = NOW - timedelta(days=1)
    assert intent_fill_orders(children(), rows)[0]["cumulative_qty"] == 2


@pytest.mark.parametrize("tomorrow_qty", [0, 3])
def test_reused_number_on_two_journaled_days_stays_two_orders(tomorrow_qty):
    first = children()[0]
    tomorrow = NOW + timedelta(hours=15)
    second = replace(
        first, child_id=2, idempotency_key="own-order-02", created_at=tomorrow
    )
    rows = [fill(1, source="reconciler")]
    if tomorrow_qty:
        rows.append(fill(2, filled_at=tomorrow, filled_qty=Decimal(tomorrow_qty)))
    orders = intent_fill_orders([second, first], list(reversed(rows)))
    assert [order["broker_order_id"] for order in orders] == ["000123", "000123"]
    assert [order["cumulative_qty"] for order in orders] == [2, tomorrow_qty]
    assert [[f["fill_id"] for f in order["fills"]] for order in orders] == [
        ["1"],
        ["2"] if tomorrow_qty else [],
    ]
    for order in orders:
        assert order["cumulative_qty"] == sum(f["qty"] for f in order["fills"])


def test_cancel_does_not_advance_the_order_day_or_double_count():
    child = children()[0]
    cancel = replace(
        child, child_id=2, action="cancel", created_at=NOW + timedelta(days=1)
    )
    assert (
        intent_fill_orders(
            [child, cancel], [fill(1), fill(2, filled_at=cancel.created_at)]
        )[0]["cumulative_qty"]
        == 2
    )
    assert (
        intent_fill_orders([child, replace(child, child_id=3)], [fill()])[0][
            "cumulative_qty"
        ]
        == 2
    )
    assert intent_fill_orders([replace(child, broker_order_id=None)], [fill()]) == []
    assert intent_fill_orders([child], [])[0]["fills"] == []


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", "test-token")
    monkeypatch.setattr(
        settings,
        "EXECUTION_INTENT_GATEWAY_TOKEN_HEADER",
        "X-Execution-Intent-Gateway-Token",
    )
    app = create_app()
    intent = intent_snapshot()
    store = MemoryGatewayStore(intent)
    store.children = children()
    store._intent_of_child[1] = intent.intent_id
    app.dependency_overrides[route.get_gateway_reader] = lambda: store

    class Reader:
        async def read_fills(self, found, journal):
            assert found == intent
            assert tuple(journal) == tuple(children())
            return intent_fill_orders(journal, [fill()])

    app.dependency_overrides[route.get_fills_reader] = Reader
    with TestClient(app) as http:
        yield http, app, f"/execution-intents/intents/{intent.intent_id}/fills"


def test_response_is_closed_and_never_exposes_accounts(client):
    http, _, path = client
    answer = http.get(path, headers={"X-Execution-Intent-Gateway-Token": "test-token"})
    assert answer.status_code == 200
    assert set(answer.json()) == {"intent_id", "orders"}
    assert set(answer.json()["orders"][0]) == {
        "broker_order_id",
        "cumulative_qty",
        "fills",
    }
    assert "12345678901" not in answer.text
    assert "account" not in answer.text


@pytest.mark.parametrize("token", [None, "wrong"])
def test_token_is_required(client, token):
    http, app, path = client

    def trap():
        raise AssertionError("must not reach DB")

    app.dependency_overrides[route.get_gateway_reader] = trap
    headers = {} if token is None else {"X-Execution-Intent-Gateway-Token": token}
    headers["Cookie"] = "session=not-a-token"
    assert http.get(path, headers=headers).status_code == 401


def test_unset_token_is_403(client, monkeypatch):
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", "")
    assert client[0].get(client[2]).status_code == 403


def test_route_off_precedes_token_and_db(client, monkeypatch):
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", False)
    http, app, path = client

    def trap():
        raise AssertionError("must not reach DB")

    app.dependency_overrides[route.get_gateway_reader] = trap
    app.dependency_overrides[route.get_fills_reader] = trap
    assert http.get(path).status_code == 404


def test_unknown_intent_is_404(client):
    http, _, _ = client
    answer = http.get(
        f"/execution-intents/intents/{uuid4()}/fills",
        headers={"X-Execution-Intent-Gateway-Token": "test-token"},
    )
    assert answer.status_code == 404


def test_db_failure_is_sanitized_503(client):
    http, app, path = client

    class BrokenReader:
        async def read_fills(self, *args):
            raise RuntimeError("account secret")

    app.dependency_overrides[route.get_fills_reader] = BrokenReader
    answer = http.get(path, headers={"X-Execution-Intent-Gateway-Token": "test-token"})
    assert answer.status_code == 503
    assert answer.json() == {"detail": "query_unavailable"}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("authoritative_available", [True, False])
async def test_cost_reader_requires_effective_authoritative_fill(
    monkeypatch, authoritative_available
):
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from app.core.timezone import trade_day_kst
    from app.services.execution_intent_gateway.query import (
        LedgerEvidence,
        LedgerOrder,
        SqlLedgerEvidenceReader,
    )

    sender = replace(children()[0], quantity=2)
    evidence = LedgerEvidence(
        orders_by_root={
            sender.idempotency_key: (
                LedgerOrder("000123", "accepted", "cancelled", 2, True),
            ),
        },
        filled_by_order_day={("123", trade_day_kst(NOW)): 2},
    )
    row = fill(
        source="reconciler",
        fee_amount=Decimal("5"),
        fee_currency="KRW",
        fee_basis="broker_reported",
    )

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def execute(self, _):
            pass

        async def scalars(self, statement):
            compiled = statement.compile(dialect=postgresql.dialect())
            assert "quarantined_at IS NULL" in str(compiled)
            assert {"manual_import", "reconciler"} in [
                set(value)
                for value in compiled.params.values()
                if isinstance(value, (tuple, list, set, frozenset))
            ]
            return self

        def all(self):
            return [row] if authoritative_available else []

        async def rollback(self):
            pass

    reader = SqlLedgerEvidenceReader(Session)
    monkeypatch.setattr(reader, "read", AsyncMock(return_value=evidence))
    measured = await reader.read_cost_fills(intent_snapshot(), [sender])
    if authoritative_available:
        [cost_fill] = measured
        assert (cost_fill.quantity, cost_fill.fee) == (2, Decimal("5"))
    else:
        assert measured is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle", ["cancelled", "expired"])
async def test_terminal_ack_with_no_booked_fills_is_not_final_quantity_proof(
    monkeypatch, lifecycle
):
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.query import (
        LedgerEvidence,
        LedgerOrder,
        SqlLedgerEvidenceReader,
    )

    sender = children()[0]
    evidence = LedgerEvidence(
        orders_by_root={
            sender.idempotency_key: (
                LedgerOrder("000123", "accepted", lifecycle, 0, True),
            )
        }
    )

    class EmptySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def execute(self, _):
            pass

        async def scalars(self, _):
            return self

        def all(self):
            return []

        async def rollback(self):
            pass

    reader = SqlLedgerEvidenceReader(EmptySession)
    monkeypatch.setattr(reader, "read", AsyncMock(return_value=evidence))
    assert await reader.read_cost_fills(intent_snapshot(side="sell"), [sender]) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_intervening_unbound_sale_invalidates_original_acquisition():
    from uuid import UUID

    from app.services.execution_intent_gateway.attributed_exits import (
        CostFill,
        read_exit_lot_proof,
    )
    from app.services.execution_intent_gateway.level_plan_source import PriorIntent

    scope = intent_snapshot(schema_version=3, plan_account_ref="acct-test")
    buy = replace(scope, intent_id=UUID(int=1), side="buy")
    unbound = replace(scope, intent_id=UUID(int=2), side="sell")
    replacement = replace(scope, intent_id=UUID(int=3), side="buy")
    exit_intent = replace(
        scope,
        intent_id=UUID(int=4),
        side="sell",
        acquisition_intent_ids=(buy.intent_id,),
    )
    history = [
        PriorIntent(intent, tuple(children()), None)
        for intent in (buy, unbound, replacement)
    ]
    fills = {
        buy.intent_id: (CostFill(1, NOW, 4, Decimal("100"), Decimal("0")),),
        unbound.intent_id: (
            CostFill(2, NOW + timedelta(minutes=1), 4, Decimal("101"), None),
        ),
        replacement.intent_id: (
            CostFill(3, NOW + timedelta(minutes=2), 4, Decimal("200"), Decimal("0")),
        ),
    }

    class Reader:
        async def read_cost_fills(self, intent, children):
            return fills[intent.intent_id]

        async def account_sales_clear(self, intent, *, since, accounted_sales):
            return True

    assert (
        await read_exit_lot_proof(
            Reader(), intent=exit_intent, history=history, quantity=4
        )
        is None
    )
    fills[buy.intent_id] = (
        replace(fills[buy.intent_id][0], execution_time_proven=True),
    )
    fills[unbound.intent_id] = (
        replace(
            fills[unbound.intent_id][0],
            filled_at=NOW - timedelta(minutes=1),
            execution_time_proven=True,
        ),
    )
    proof = await read_exit_lot_proof(
        Reader(), intent=exit_intent, history=history, quantity=4
    )
    assert proof is not None and proof.unit_cost == Decimal("100")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["v1", "direct"])
async def test_account_sale_outside_v3_invalidates_the_original_lot(origin):
    from uuid import UUID

    from app.services.execution_intent_gateway.attributed_exits import (
        CostFill,
        read_exit_lot_proof,
    )
    from app.services.execution_intent_gateway.level_plan_source import PriorIntent

    buy = intent_snapshot(schema_version=3, plan_account_ref="acct-test", side="buy")
    sale = replace(
        buy, intent_id=UUID(int=9), side="sell", acquisition_intent_ids=(buy.intent_id,)
    )
    history = [PriorIntent(buy, tuple(children()), None)]

    class Reader:
        async def read_cost_fills(self, intent, children):
            return (CostFill(1, NOW, 4, Decimal("100"), Decimal(0)),)

        async def account_sales_clear(self, intent, *, since, accounted_sales):
            return False  # An account-wide read found an unbound sale of this origin.

    assert (
        await read_exit_lot_proof(Reader(), intent=sale, history=history, quantity=4)
        is None
    ), origin


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("prior_exit", [False, True])
async def test_kis_order_timestamps_cannot_prove_the_fifo_slice(prior_exit):
    from uuid import UUID

    from app.services.execution_intent_gateway.attributed_exits import (
        CostFill,
        read_exit_lot_proof,
    )
    from app.services.execution_intent_gateway.level_plan_source import PriorIntent

    cheap = intent_snapshot(schema_version=3, plan_account_ref="acct-test", side="buy")
    costly = replace(cheap, intent_id=UUID(int=2))
    earlier_sale = replace(
        cheap,
        intent_id=UUID(int=3),
        side="sell",
        acquisition_intent_ids=(cheap.intent_id, costly.intent_id),
    )
    sale = replace(
        earlier_sale, intent_id=UUID(int=4), acquisition_intent_ids=(cheap.intent_id,)
    )
    fills = {
        cheap.intent_id: (CostFill(1, NOW, 4, Decimal("100"), Decimal(0)),),
        costly.intent_id: (
            CostFill(2, NOW + timedelta(seconds=1), 4, Decimal("200"), Decimal(0)),
        ),
        earlier_sale.intent_id: (
            CostFill(3, NOW + timedelta(seconds=2), 2, Decimal("250"), None),
        ),
    }
    history = [
        PriorIntent(intent, tuple(children()), None)
        for intent in ((cheap, costly, earlier_sale) if prior_exit else (cheap, costly))
    ]

    class Reader:
        async def read_cost_fills(self, intent, children):
            return fills[intent.intent_id]

        async def account_sales_clear(self, intent, *, since, accounted_sales):
            return True

    proof = await read_exit_lot_proof(
        Reader(), intent=sale, history=history, quantity=1
    )
    if prior_exit:
        assert proof is None
    else:
        assert proof is not None and proof.unit_cost is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["broker", "order_ledger", "v1_claim", "clear"])
async def test_account_sale_proof_checks_mock_broker_ledger_and_v1_claims(
    monkeypatch, source
):
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway import level_plan_issuer, query
    from app.services.execution_ledger import kis_mock_rest

    intent = intent_snapshot(side="sell", plan_account_ref="acct-test")
    monkeypatch.setattr(level_plan_issuer, "kis_mock_account_ref", lambda: "acct-test")
    day = query.trade_day_kst(NOW)
    order = {
        "odno": "00800",
        "ord_dt": day,
        "pdno": intent.symbol,
        "sll_buy_dvsn_cd": "01",
        "tot_ccld_qty": "4",
    }
    broker = AsyncMock(return_value=[order] if source == "broker" else [])
    monkeypatch.setattr(kis_mock_rest, "read_mock_kr_orders", broker)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def scalar(self, statement):
            assert "schema_version" in str(statement.compile())
            return 1 if source == "v1_claim" else None

        async def execute(self, statement):
            sql = str(statement.compile())
            if "kis_mock_order_ledger" in sql and source == "order_ledger":
                return [("00800", NOW)]
            return []

    reader = query.SqlLedgerEvidenceReader(Session)
    assert await reader.account_sales_clear(
        intent, since=NOW, accounted_sales=frozenset()
    ) == (source == "clear")
    assert broker.await_args.kwargs["side"] == "01"
    assert broker.await_args.kwargs["symbol"] == intent.symbol


@pytest.mark.unit
@pytest.mark.asyncio
async def test_full_kis_mock_rest_execution_flows_through_reconciler_to_cost_reader(
    monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway import query
    from app.services.execution_ledger import kis_mock_rest, reconciler
    from tests.services.execution_ledger.test_reconciler import FakeRepo

    day = query.trade_day_kst(NOW)

    class Broker:
        def __init__(self, *, is_mock):
            assert is_mock is True

        async def inquire_daily_order_domestic(self, **kwargs):
            assert kwargs["is_mock"] is kwargs["require_complete"] is True
            return [
                {
                    "odno": "000123",
                    "ord_dt": day,
                    "ord_tmd": "102000",
                    "pdno": "005930",
                    "sll_buy_dvsn_cd": "02",
                    "tot_ccld_qty": "2",
                    "ord_qty": "2",
                    "tot_ccld_amt": "140000",
                }
            ]

    monkeypatch.setattr(kis_mock_rest, "KISClient", Broker)
    monkeypatch.setattr(
        reconciler, "settings", SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=True)
    )
    repo = FakeRepo()
    result = await reconciler.ExecutionLedgerReconciler(repo).run(
        "kis", kis_mock=True, dry_run=False
    )
    assert result.committed_insert == 1
    [written] = repo.upserts
    assert (written.account_mode, written.source) == ("mock", "reconciler")
    assert repo.runs[0].notes == "markets=kr; account_mode=mock"
    row = ExecutionLedger(id=42, **written.model_dump())

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def execute(self, _statement):
            pass

        async def scalars(self, statement):
            assert "quarantined_at IS NULL" in str(statement.compile())
            return self

        def all(self):
            return [row]

        async def rollback(self):
            pass

    sender = replace(children()[0], quantity=2)
    reader = query.SqlLedgerEvidenceReader(Session)
    monkeypatch.setattr(
        reader,
        "read",
        AsyncMock(
            return_value=query.LedgerEvidence(
                orders_by_root={
                    sender.idempotency_key: (
                        query.LedgerOrder("000123", "accepted", "reconciled", 2),
                    )
                },
                filled_by_order_day={("123", day): 2},
            )
        ),
    )
    [proven] = await reader.read_cost_fills(intent_snapshot(), [sender])
    assert (proven.quantity, proven.price, proven.fee) == (2, Decimal("70000"), None)
    assert not proven.execution_time_proven

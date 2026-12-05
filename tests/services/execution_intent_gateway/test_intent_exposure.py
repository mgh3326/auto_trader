"""hk 6066 (6033 K2): the read-only ``exposure`` block of ``GET /intents/<id>``.

The block reports what the cap rules already count. These tests pin that it never
disagrees with them, that a confirmed cancel is evidence and not a release (D-4),
and that every field the route answered before is still answered unchanged.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.routers import execution_intent_gateway as route
from app.schemas.execution_intent import SubmitChild
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
    Refusal,
    _exposure_by_order,
    decide,
)
from app.services.execution_intent_gateway.exposure import (
    RELEASE,
    build_kis_exposure,
    build_upbit_exposure,
)
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    LedgerOrder,
    build_reconciliation,
    executed_by_order_day,
    fill_floor_by_order_day,
    reconciliation_json,
)
from app.services.execution_intent_gateway.upbit_decisions import sent_exposure
from app.services.execution_intent_gateway.upbit_query import (
    build_upbit_reconciliation,
    filled_by_uuid,
    upbit_reconciliation_json,
)
from app.services.kis_mock_runner.control import KillMode
from app.services.strategy_sleeves.intent_orders import (
    ChildOrderEvidence,
    IntentChildOrder,
)
from tests.services.execution_intent_gateway.support import (
    MemoryGatewayStore,
    intent_snapshot,
)
from tests.services.execution_intent_gateway.test_intent_query import (
    SENT_AT,
    SENT_DAY,
    _child,
    _ledger,
)
from tests.services.execution_intent_gateway.upbit_support import (
    NOW,
    child_row,
    upbit_intent,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
TOKEN = "exposure-test-token"
HEADERS = {"X-Execution-Intent-Gateway-Token": TOKEN}
SUBMIT = _child(1, "key-00001", ChildState.ACCEPTED, order_id="1001")


def _evidence(
    ledger: LedgerOrder | None, *, filled: int = 0, root: str = "key-00001"
) -> LedgerEvidence:
    return LedgerEvidence(
        orders_by_root={} if ledger is None else {root: (ledger,)},
        filled_by_order_day={("1001", SENT_DAY): filled} if filled else {},
        fill_floor_by_order_day={("1001", SENT_DAY): filled} if filled else {},
    )


# kis_mock: counts


def test_counts_are_the_cap_functions_own_high_water_figures() -> None:
    children = [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.ACCEPTED,
            action="amend",
            target="key-00001",
            quantity=4,
            price=71_000,
            order_id="1001",
        ),
        _child(3, "key-00003", ChildState.REFUSED, quantity=9, reason="x"),
        _child(4, "key-00004", ChildState.UNCERTAIN, quantity=2, price=60_000),
    ]
    intent = intent_snapshot()
    block = build_kis_exposure(intent, children, LedgerEvidence())
    by_order = _exposure_by_order(children)
    assert block["counted"] == {
        "quantity": sum(q for q, _ in by_order.values()),
        "notional_krw": sum(n for _, n in by_order.values()),
    }
    assert [
        (
            o["root_idempotency_key"],
            o["high_water_quantity"],
            o["high_water_notional_krw"],
        )
        for o in block["orders"]
    ] == [(root, q, n) for root, (q, n) in by_order.items()]
    # The amend kept the higher quantity and the higher notional of the two.
    assert by_order["key-00001"] == (10, 700_000)
    assert block["cap"] == {
        "max_quantity": 10,
        "max_notional_krw": 1_000_000,
        "max_single_notional_krw": block["cap"]["max_single_notional_krw"],
    }
    assert block["remaining"] == {
        "quantity": max(0, 10 - block["counted"]["quantity"]),
        "notional_krw": max(0, 1_000_000 - block["counted"]["notional_krw"]),
    }
    assert block["release"] == RELEASE == "none"


def test_no_children_means_nothing_counted_and_the_full_cap_remains() -> None:
    block = build_kis_exposure(intent_snapshot(), [], LedgerEvidence())
    assert block["counted"] == {"quantity": 0, "notional_krw": 0}
    assert block["remaining"] == {"quantity": 10, "notional_krw": 1_000_000}
    assert block["orders"] == []


def test_remaining_never_goes_below_zero() -> None:
    block = build_kis_exposure(
        intent_snapshot(max_quantity=3, max_notional_krw=100_000),
        [SUBMIT],
        LedgerEvidence(),
    )
    assert block["remaining"] == {"quantity": 0, "notional_krw": 0}


# kis_mock: confirmed cancel is evidence only (D-4)


def _cancel_of_submit() -> list[ChildSnapshot]:
    return [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.ACCEPTED,
            action="cancel",
            target="key-00001",
            order_id="1001",
        ),
    ]


def test_a_confirmed_cancel_with_no_fill_is_reported_and_frees_nothing() -> None:
    children = _cancel_of_submit()
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    block = build_kis_exposure(intent_snapshot(), children, _evidence(ledger))
    [order] = block["orders"]
    assert order["cancel_evidence"] == {
        "broker_terminal": "cancelled",
        "ledger_fill_qty": "0",
        "confirmed_cancel_no_fill": True,
        "reason": None,
        # The cancel confirmation does not say how much had filled, and no fill
        # notice is not "nothing traded": the total stays open.
        "broker_final_filled_qty": None,
        "broker_final_filled_qty_reason": "cancel_fill_total_unrecorded",
        # What the fill notices add up to is a lower bound, labelled as one.
        "ledger_filled_qty_lower_bound": "0",
        "ledger_filled_qty_lower_bound_basis": "execution_ledger_fill_notices",
        "ledger_filled_qty_lower_bound_reason": None,
    }
    # D-4: the cancelled order still counts in full, and the remaining is unchanged.
    assert block["counted"]["quantity"] == 10
    assert block["remaining"]["quantity"] == 0
    assert block["release"] == "none"


@pytest.mark.parametrize(
    ("ledger", "filled", "reason"),
    [
        (
            _ledger(lifecycle="cancelled", status="cancelled", confirmed=False),
            0,
            "broker_terminal_unproven",
        ),
        (
            _ledger(lifecycle="cancelled", status="cancelled", confirmed=None),
            0,
            "broker_terminal_unproven",
        ),
        (_ledger(lifecycle="accepted"), 0, "broker_terminal_unproven"),
        (
            _ledger(
                lifecycle="cancelled", status="cancelled", confirmed=True, filled=3
            ),
            3,
            "filled",
        ),
        (
            _ledger(
                lifecycle="cancelled", status="cancelled", confirmed=True, filled=5
            ),
            3,
            "fill_evidence_conflict",
        ),
        (_ledger(lifecycle="expired", status="accepted"), 0, "expired_not_cancel"),
    ],
)
def test_unproven_or_filled_cancels_are_not_confirmed(
    ledger: LedgerOrder, filled: int, reason: str
) -> None:
    block = build_kis_exposure(
        intent_snapshot(), _cancel_of_submit(), _evidence(ledger, filled=filled)
    )
    [order] = block["orders"]
    assert order["cancel_evidence"]["confirmed_cancel_no_fill"] is False
    assert order["cancel_evidence"]["reason"] == reason


def test_no_ledger_row_is_not_evidence_of_a_cancel() -> None:
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), LedgerEvidence())
    [order] = block["orders"]
    assert order["cancel_evidence"]["reason"] == "no_ledger_evidence"
    assert order["cancel_evidence"]["confirmed_cancel_no_fill"] is False


def test_two_ledger_rows_for_one_order_confirm_nothing() -> None:
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    evidence = LedgerEvidence(orders_by_root={"key-00001": (ledger, ledger)})
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), evidence)
    assert block["orders"][0]["cancel_evidence"]["reason"] == "ledger_row_ambiguous"


# Cap decisions are the same with or without the block (acceptance 3)


def _decide(intent: IntentSnapshot, children: Sequence[ChildSnapshot], quantity: int):
    request = SubmitChild(
        action="submit",
        idempotency_key="key-new-01",
        intent_id=intent.intent_id,
        quantity=quantity,
        limit_price_krw=70_000,
    )
    return decide(
        request,
        intent=intent,
        children=children,
        now=SENT_AT,
        kill_mode=KillMode.ACTIVE,
        forwarder_accounts=frozenset({"kis_mock"}),
    )


def test_building_the_block_changes_no_cap_decision() -> None:
    intent = intent_snapshot(max_quantity=14, max_position_after=14)
    children = _cancel_of_submit()
    evidence = _evidence(
        _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    )
    before = {q: _decide(intent, children, q) for q in range(1, 8)}
    snapshot = list(children)
    block = build_kis_exposure(intent, children, evidence)
    after = {q: _decide(intent, children, q) for q in range(1, 8)}
    assert before == after
    assert children == snapshot
    # remaining names exactly the boundary the cap check enforces, with the
    # confirmed-cancel order still counted: 4 more fit, 5 do not.
    assert block["remaining"]["quantity"] == 4
    assert before[4].refusal is None
    assert before[5].refusal is Refusal.QUANTITY_CAP_EXCEEDED


# kis_mock: existing fields are byte-identical


def test_kis_route_keeps_every_existing_field_and_adds_exposure() -> None:
    intent = intent_snapshot()
    children = _cancel_of_submit()
    evidence = _evidence(
        _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    )
    store = MemoryGatewayStore(intent)
    for child in children:
        store.children.append(child)
        store._intent_of_child[child.child_id] = intent.intent_id

    class _Reader:
        async def read(self, *_: Any) -> LedgerEvidence:
            return evidence

    client = _client(store, evidence_reader=_Reader())
    answer = client.get(
        f"/execution-intents/intents/{intent.intent_id}", headers=HEADERS
    )
    assert answer.status_code == 200
    body = answer.json()
    expected = reconciliation_json(
        intent.intent_id, children, build_reconciliation(children, evidence)
    )
    assert {k: v for k, v in body.items() if k != "exposure"} == expected
    assert list(body)[: len(expected)] == list(expected)
    assert body["exposure"] == build_kis_exposure(intent, children, evidence)


# upbit_live


def _order(
    key: str,
    *,
    child_id: int = 1,
    uuid: str | None = "uuid-1",
    quantity: str = "10",
    evidence: tuple[str, str] | None = None,
    mode: str = "live",
) -> IntentChildOrder:
    return IntentChildOrder(
        child_id=child_id,
        intent_id=upbit_intent().intent_id,
        idempotency_key=key,
        symbol="KRW-XRP",
        side="buy",
        execution_mode=mode,
        decision_ref="d",
        state="accepted",
        quantity=Decimal(quantity),
        limit_price=Decimal("3000"),
        broker_order_id=uuid,
        intent_created_at=NOW,
        created_at=NOW,
        finished_at=NOW,
        evidence=None
        if evidence is None
        else ChildOrderEvidence(
            order_uuid=uuid or "uuid-found",
            broker_state=evidence[0],
            executed_volume=Decimal(evidence[1]),
            remaining_volume=None,
            observed_at=NOW,
        ),
    )


def test_upbit_counts_are_sent_exposure_with_exact_decimals() -> None:
    children = [
        child_row("k1", quantity="10.5", price=3_000, child_id=1),
        child_row(
            "k2", quantity="1", price=3_000, child_id=2, broker_order_id="uuid-2"
        ),
        child_row(
            "k3",
            state=ChildState.NOT_SENT,
            quantity="9",
            child_id=3,
            broker_order_id=None,
        ),
        child_row("k4", state=ChildState.REFUSED, quantity="9", child_id=4),
        child_row(
            "k5", action="cancel", quantity=None, price=None, child_id=5, target="k1"
        ),
    ]
    intent = upbit_intent()
    block = build_upbit_exposure(intent, children, [], {})
    quantity, notional = sent_exposure(children)
    assert (quantity, notional) == (Decimal("11.5"), Decimal("34500"))
    assert block["counted"] == {"quantity": "11.5", "notional_krw": "34500"}
    assert [o["root_idempotency_key"] for o in block["orders"]] == ["k1", "k2"]
    assert block["orders"][0]["high_water_quantity"] == "10.5"
    assert block["orders"][0]["high_water_notional_krw"] == "31500"
    assert block["cap"] == {"max_quantity": "160", "max_notional_krw": "480000"}
    assert block["remaining"] == {"quantity": "148.5", "notional_krw": "445500"}
    assert block["release"] == "none"


def test_an_upbit_sell_has_a_quantity_cap_only() -> None:
    block = build_upbit_exposure(upbit_intent(side="sell"), [child_row("k1")], [], {})
    assert block["cap"]["max_notional_krw"] is None
    assert block["remaining"]["notional_krw"] is None
    assert block["remaining"]["quantity"] == "150"


def test_an_upbit_v3_sell_exposes_its_notional_cap() -> None:
    intent = replace(upbit_intent(side="sell"), schema_version=3)
    block = build_upbit_exposure(intent, [child_row("k1")], [], {})
    assert block["cap"]["max_notional_krw"] == "480000"
    assert block["counted"]["notional_krw"] == "30000"
    assert block["remaining"]["notional_krw"] == "450000"


def test_an_upbit_cancelled_order_with_no_fill_is_evidence_and_frees_nothing() -> None:
    children = [child_row("k1")]
    block = build_upbit_exposure(
        upbit_intent(),
        children,
        [_order("k1", evidence=("cancel", "0"))],
        {"uuid-1": Decimal("0")},
    )
    [order] = block["orders"]
    assert order["cancel_evidence"] == {
        "broker_terminal": "cancel",
        "ledger_fill_qty": "0",
        "confirmed_cancel_no_fill": True,
        "reason": None,
        "broker_final_filled_qty": "0",
        "broker_final_filled_qty_reason": None,
        "ledger_filled_qty_lower_bound": "0",
        "ledger_filled_qty_lower_bound_basis": "execution_ledger_fill_notices",
        "ledger_filled_qty_lower_bound_reason": None,
    }
    assert block["counted"]["quantity"] == "10"
    assert block["remaining"]["quantity"] == "150"


@pytest.mark.parametrize(
    ("order", "ledger", "reason"),
    [
        (_order("k1", evidence=("cancel", "2")), "2", "filled"),
        (_order("k1", evidence=("cancel", "0")), "2", "filled"),
        (_order("k1", evidence=("done", "10")), "10", "filled"),
        (_order("k1", evidence=("done", "0")), "0", "ended_not_cancel"),
        (_order("k1", evidence=None), "0", "no_order_evidence"),
        (_order("k1", mode="shadow"), "0", "shadow_order"),
    ],
)
def test_upbit_unconfirmed_cancels(
    order: IntentChildOrder, ledger: str, reason: str
) -> None:
    block = build_upbit_exposure(
        upbit_intent(), [child_row("k1")], [order], {"uuid-1": Decimal(ledger)}
    )
    evidence = block["orders"][0]["cancel_evidence"]
    assert evidence["confirmed_cancel_no_fill"] is False
    assert evidence["reason"] == reason


def test_upbit_open_order_has_no_terminal_proof() -> None:
    block = build_upbit_exposure(upbit_intent(), [child_row("k1")], [_order("k1")], {})
    evidence = block["orders"][0]["cancel_evidence"]
    assert evidence["reason"] == "no_order_evidence"
    assert evidence["broker_terminal"] is None


def test_upbit_route_keeps_every_existing_field_and_adds_exposure() -> None:
    intent = upbit_intent()
    children = [child_row("k1")]
    orders = [_order("k1", evidence=("cancel", "0"))]

    class _Store(MemoryGatewayStore):
        async def read_intent_orders(
            self, _intent: IntentSnapshot
        ) -> list[IntentChildOrder]:
            return orders

    class _Fills:
        async def read_fills(self, *_: Any) -> list[dict[str, Any]]:
            return [{"broker_order_id": "uuid-1", "cumulative_qty": "0", "fills": []}]

    store = _Store(intent)
    store.children.extend(children)
    for child in children:
        store._intent_of_child[child.child_id] = intent.intent_id
    client = _client(store, fills_reader=_Fills(), upbit_store=store)
    answer = client.get(
        f"/execution-intents/intents/{intent.intent_id}", headers=HEADERS
    )
    assert answer.status_code == 200
    body = answer.json()
    fills = [{"broker_order_id": "uuid-1", "cumulative_qty": "0", "fills": []}]
    expected = upbit_reconciliation_json(
        intent.intent_id,
        children,
        build_upbit_reconciliation(children, orders, filled_by_uuid(fills)),
    )
    assert {k: v for k, v in body.items() if k != "exposure"} == expected
    assert list(body)[: len(expected)] == list(expected)
    assert body["exposure"] == build_upbit_exposure(
        intent, children, orders, filled_by_uuid(fills)
    )


# Boundaries


def test_the_block_is_pure_and_the_decision_modules_never_import_it() -> None:
    base = ROOT / "app/services/execution_intent_gateway"
    tree = ast.parse((base / "exposure.py").read_text("utf-8"))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    for name in imported:
        assert not any(
            part in name for part in ("sqlalchemy", "httpx", "app.core.db")
        ), name
        assert not name.endswith(
            ("forwarder", "_store", ".store", ".gateway", "upbit_gateway")
        ), name
    for decision_module in (
        "decisions.py",
        "upbit_decisions.py",
        "gateway.py",
        "upbit_gateway.py",
    ):
        source = (base / decision_module).read_text("utf-8")
        assert "execution_intent_gateway.exposure" not in source, decision_module


def _client(
    store: MemoryGatewayStore,
    *,
    evidence_reader: Any = None,
    fills_reader: Any = None,
    upbit_store: Any = None,
) -> TestClient:
    app = create_app()
    app.dependency_overrides[route.get_gateway_reader] = lambda: store
    if evidence_reader is not None:
        app.dependency_overrides[route.get_evidence_reader] = lambda: evidence_reader
    if fills_reader is not None:
        app.dependency_overrides[route.get_fills_reader] = lambda: fills_reader
    if upbit_store is not None:
        app.dependency_overrides[route.get_upbit_store] = lambda: upbit_store
    return TestClient(app)


@pytest.fixture(autouse=True)
def _route_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", TOKEN)


# hk 8004: broker_final_filled_qty -- served from broker evidence, null (never 0)
# with a reason while it is unknown. Fillwire sizes dependent sells from it.


def _final(block: dict[str, Any]) -> tuple[Any, Any]:
    evidence = block["orders"][0]["cancel_evidence"]
    return (
        evidence["broker_final_filled_qty"],
        evidence["broker_final_filled_qty_reason"],
    )


def _kis_final(
    ledger: LedgerOrder | None, *, filled: int = 0, children=None
) -> tuple[Any, Any]:
    block = build_kis_exposure(
        intent_snapshot(),
        _cancel_of_submit() if children is None else children,
        _evidence(ledger, filled=filled),
    )
    return _final(block)


def test_a_partial_fill_before_a_confirmed_cancel_is_not_a_final_quantity() -> None:
    # The notices seen are a lower bound: one still in flight would be missing.
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=4
    )
    assert _kis_final(ledger, filled=4) == (None, "cancel_fill_total_unrecorded")


def test_a_fully_filled_single_order_is_final_without_any_cancel() -> None:
    ledger = _ledger(lifecycle="fill", status="accepted", filled=10)
    assert _kis_final(ledger, filled=10, children=[SUBMIT]) == ("10", None)


def test_a_fully_filled_order_is_final_even_if_a_cancel_followed() -> None:
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=10
    )
    assert _kis_final(ledger, filled=10) == ("10", None)


def test_a_confirmed_cancel_with_no_ledger_rows_and_no_estimate_is_never_zero() -> None:
    """The trap: the row has no estimate (it defaults to 0) and no notice was seen.

    That is an absence of evidence, not a broker statement that nothing traded.
    """
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    assert _kis_final(ledger) == (None, "cancel_fill_total_unrecorded")


def test_a_filled_replacement_does_not_prove_the_order_before_it() -> None:
    children = [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.ACCEPTED,
            action="amend",
            target="key-00001",
            quantity=4,
            order_id="1002",
        ),
    ]
    ledger = LedgerOrder("1002", "accepted", "fill", 4, None)
    evidence = LedgerEvidence(
        orders_by_root={"key-00001": (ledger,)},
        filled_by_order_day={("1002", SENT_DAY): 4},
        fill_floor_by_order_day={("1002", SENT_DAY): 4},
    )
    block = build_kis_exposure(intent_snapshot(), children, evidence)
    values = {
        (
            o["cancel_evidence"]["broker_final_filled_qty"],
            o["cancel_evidence"]["broker_final_filled_qty_reason"],
        )
        for o in block["orders"]
    }
    # The replacement is filled, but the order before it may have filled in part
    # and its notices are as open as any other: nothing is served as final.
    assert values == {(None, "replacement_fills_unproven")}


@pytest.mark.parametrize(
    ("ledger", "filled", "reason"),
    [
        # open or soft-cancelled orders are not finished at the broker
        (_ledger(lifecycle="accepted"), 0, "broker_terminal_unproven"),
        (_ledger(lifecycle="pending", filled=3), 3, "broker_terminal_unproven"),
        (
            _ledger(lifecycle="cancelled", status="cancelled", confirmed=False),
            2,
            "broker_terminal_unproven",
        ),
        (
            _ledger(lifecycle="cancelled", status="cancelled", confirmed=None),
            2,
            "broker_terminal_unproven",
        ),
        # a partial fill short of the order is not final either
        (_ledger(lifecycle="fill", filled=4), 4, "broker_terminal_unproven"),
        # a local expiry classification is not broker evidence
        (
            _ledger(lifecycle="expired", status="accepted"),
            0,
            "expiry_not_broker_evidence",
        ),
        # the estimate knows of more than the execution ledger shows
        (
            _ledger(
                lifecycle="cancelled", status="cancelled", confirmed=True, filled=5
            ),
            3,
            "fill_evidence_conflict",
        ),
        # a fill claimed without a readable quantity
        (
            LedgerOrder("1001", "accepted", "cancelled", None, True),
            0,
            "fill_evidence_conflict",
        ),
    ],
)
def test_an_unproven_final_quantity_is_null_with_a_reason_never_zero(
    ledger: LedgerOrder, filled: int, reason: str
) -> None:
    assert _kis_final(ledger, filled=filled) == (None, reason)


def test_no_ledger_row_has_no_final_quantity() -> None:
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), LedgerEvidence())
    assert _final(block) == (None, "no_ledger_evidence")


def test_two_ledger_rows_or_a_shared_order_have_no_final_quantity() -> None:
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    two = LedgerEvidence(orders_by_root={"key-00001": (ledger, ledger)})
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), two)
    assert _final(block) == (None, "ledger_row_ambiguous")
    twin = [
        SUBMIT,
        _child(2, "key-00002", ChildState.ACCEPTED, order_id="1001"),
    ]
    both = LedgerEvidence(
        orders_by_root={
            "key-00001": (ledger,),
            "key-00002": (_ledger(lifecycle="cancelled", confirmed=True),),
        }
    )
    block = build_kis_exposure(intent_snapshot(), twin, both)
    assert all(
        o["cancel_evidence"]["broker_final_filled_qty"] is None
        and o["cancel_evidence"]["broker_final_filled_qty_reason"]
        == "order_identity_ambiguous"
        for o in block["orders"]
    )


def test_an_amend_with_an_unknown_outcome_may_have_replaced_the_order() -> None:
    children = [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.UNCERTAIN,
            action="amend",
            target="key-00001",
            quantity=4,
        ),
        _child(
            3,
            "key-00003",
            ChildState.ACCEPTED,
            action="cancel",
            target="key-00001",
            order_id="1001",
        ),
    ]
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    assert _kis_final(ledger, children=children) == (None, "replacement_unseen")


def test_the_final_quantity_never_changes_the_counted_exposure() -> None:
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=4
    )
    block = build_kis_exposure(
        intent_snapshot(), _cancel_of_submit(), _evidence(ledger, filled=4)
    )
    assert block["counted"]["quantity"] == 10
    assert block["release"] == "none"


@pytest.mark.parametrize(
    ("state", "executed", "ledger", "expected"),
    [
        ("cancel", "3", "3", ("3", None)),
        ("cancel", "3", "0", ("3", None)),  # a late ledger is not a conflict
        ("done", "10", "10", ("10", None)),
        ("cancel", "0", "0", ("0", None)),  # the broker itself said nothing traded
        ("cancel", "3", "5", (None, "fill_evidence_conflict")),
        ("wait", "2", "2", (None, "broker_terminal_unproven")),
        ("watch", "0", "0", (None, "broker_terminal_unproven")),
    ],
)
def test_upbit_final_quantity_is_the_brokers_executed_volume(
    state: str, executed: str, ledger: str, expected: tuple[Any, Any]
) -> None:
    block = build_upbit_exposure(
        upbit_intent(),
        [child_row("k1")],
        [_order("k1", evidence=(state, executed))],
        {"uuid-1": Decimal(ledger)},
    )
    assert _final(block) == expected


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (_order("k1", evidence=None), "no_order_evidence"),
        (_order("k1", mode="shadow"), "shadow_order"),
    ],
)
def test_upbit_without_broker_evidence_the_final_quantity_is_null(
    order: IntentChildOrder, reason: str
) -> None:
    block = build_upbit_exposure(
        upbit_intent(), [child_row("k1")], [order], {"uuid-1": Decimal(0)}
    )
    assert _final(block) == (None, reason)


def test_upbit_with_no_matching_order_row_is_null_too() -> None:
    block = build_upbit_exposure(upbit_intent(), [child_row("k1")], [], {})
    assert _final(block) == (None, "no_order_evidence")


# hk 8004 (design decision r869191semr): ledger_filled_qty_lower_bound -- what
# Fillwire may size a dependent sell from while the final quantity is unknown. A
# separate, explicitly labelled lower bound; broker_final_filled_qty stays null.


def _lower(block: dict[str, Any], index: int = 0) -> tuple[Any, Any, Any]:
    evidence = block["orders"][index]["cancel_evidence"]
    return (
        evidence["ledger_filled_qty_lower_bound"],
        evidence["ledger_filled_qty_lower_bound_basis"],
        evidence["ledger_filled_qty_lower_bound_reason"],
    )


def _kis_block(ledger: LedgerOrder | None, *, filled: int = 0, children=None) -> Any:
    return build_kis_exposure(
        intent_snapshot(),
        _cancel_of_submit() if children is None else children,
        _evidence(ledger, filled=filled),
    )


def test_a_partial_fill_before_a_confirmed_cancel_gives_a_lower_bound_not_a_final() -> (
    None
):
    """The Fillwire case: the entry was cancelled after 4 of 10 filled."""
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=4
    )
    block = _kis_block(ledger, filled=4)
    assert _lower(block) == ("4", "execution_ledger_fill_notices", None)
    # The broker's total stays unknown: a notice still in flight would be missing.
    assert _final(block) == (None, "cancel_fill_total_unrecorded")


def test_no_fill_notice_is_a_lower_bound_of_zero_never_a_final_zero() -> None:
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    block = _kis_block(ledger)
    assert _lower(block) == ("0", "execution_ledger_fill_notices", None)
    assert _final(block) == (None, "cancel_fill_total_unrecorded")


def test_a_fully_filled_order_has_a_lower_bound_equal_to_its_final() -> None:
    ledger = _ledger(lifecycle="fill", status="accepted", filled=10)
    block = _kis_block(ledger, filled=10, children=[SUBMIT])
    assert _lower(block) == ("10", "execution_ledger_fill_notices", None)
    assert _final(block) == ("10", None)


def test_an_open_order_has_a_lower_bound_too() -> None:
    ledger = _ledger(lifecycle="pending", filled=3)
    block = _kis_block(ledger, filled=3, children=[SUBMIT])
    assert _lower(block) == ("3", "execution_ledger_fill_notices", None)
    assert _final(block)[0] is None


def test_the_ledger_rows_estimate_never_raises_the_lower_bound() -> None:
    """The row's ``filled_qty`` is a holdings estimate shared out from a whole
    symbol's change: it can exceed the notices, and the bound ignores it (it counts
    notices only), so it can only be too low, never too high."""
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=9
    )
    assert _lower(_kis_block(ledger, filled=3))[0] == "3"


def test_the_lower_bound_is_refused_when_the_fills_cannot_be_tied_to_the_order() -> (
    None
):
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    # more fills than the order has: a reused number's fills, not this order's
    over = _kis_block(ledger, filled=11)
    assert _lower(over) == (None, None, "fill_evidence_conflict")
    # two ledger rows for one lineage
    two = LedgerEvidence(orders_by_root={"key-00001": (ledger, ledger)})
    assert _lower(build_kis_exposure(intent_snapshot(), _cancel_of_submit(), two)) == (
        None,
        None,
        "ledger_row_ambiguous",
    )
    # a replacement the journal cannot name
    children = [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.UNCERTAIN,
            action="amend",
            target="key-00001",
            quantity=4,
        ),
    ]
    assert _lower(_kis_block(ledger, children=children)) == (
        None,
        None,
        "replacement_unseen",
    )
    # one order shared by two lineages
    twin = [SUBMIT, _child(2, "key-00002", ChildState.ACCEPTED, order_id="1001")]
    both = LedgerEvidence(
        orders_by_root={
            "key-00001": (ledger,),
            "key-00002": (_ledger(lifecycle="cancelled", confirmed=True),),
        }
    )
    shared = build_kis_exposure(intent_snapshot(), twin, both)
    assert all(
        _lower(shared, i) == (None, None, "order_identity_ambiguous")
        for i in range(len(shared["orders"]))
    )


def test_an_amend_that_kept_the_order_number_is_not_counted_twice() -> None:
    """The same order listed twice would double its fills and over-state the bound."""
    children = [
        SUBMIT,
        _child(
            2,
            "key-00002",
            ChildState.ACCEPTED,
            action="amend",
            target="key-00001",
            quantity=4,
            order_id="1001",
        ),
    ]
    ledger = _ledger(lifecycle="fill", status="accepted", filled=4)
    block = _kis_block(ledger, filled=4, children=children)
    assert all(_lower(block, i)[0] is None for i in range(len(block["orders"]))), [
        _lower(block, i) for i in range(len(block["orders"]))
    ]
    assert all(
        _lower(block, i)[2] == "order_identity_ambiguous"
        for i in range(len(block["orders"]))
    )


def test_the_lower_bound_never_changes_the_counted_exposure() -> None:
    ledger = _ledger(
        lifecycle="cancelled", status="cancelled", confirmed=True, filled=4
    )
    block = _kis_block(ledger, filled=4)
    assert block["counted"]["quantity"] == 10
    assert block["remaining"]["quantity"] == 0 and block["release"] == "none"


# mergewake #2885: fillwire and the in-app monitor derive their own fill_seq for one
# execution (ROB-1379), so one fill can be two websocket rows until a reconcile books
# the order. The bound is checked at the row level, through the real functions.

DAY_ORDERS = {("1001", SENT_DAY)}
AUTHORITY = "reconciler"


def _rows_evidence(ledger: LedgerOrder, rows: list[tuple[str, Any, str, Any]]):
    return LedgerEvidence(
        orders_by_root={"key-00001": (ledger,)},
        filled_by_order_day=executed_by_order_day(rows, DAY_ORDERS),
        fill_floor_by_order_day=fill_floor_by_order_day(rows, DAY_ORDERS),
    )


def _row(quantity: int, source: str = "websocket") -> tuple[str, Any, str, Any]:
    return ("1001", quantity, source, SENT_AT)


def test_the_floor_is_not_the_sum_of_notices_that_two_producers_may_repeat() -> None:
    rows = [_row(5), _row(5)]  # one fill of 5, written by two producers
    assert executed_by_order_day(rows, DAY_ORDERS) == {("1001", SENT_DAY): 10}
    assert fill_floor_by_order_day(rows, DAY_ORDERS) == {("1001", SENT_DAY): 5}


def test_a_half_filled_order_recorded_twice_is_not_served_as_final_or_over_bounded() -> (
    None
):
    """The over-claim: 2 x 5 adds up to the whole order of 10."""
    ledger = _ledger(lifecycle="fill", status="accepted", filled=10)
    block = build_kis_exposure(
        intent_snapshot(), [SUBMIT], _rows_evidence(ledger, [_row(5), _row(5)])
    )
    assert _lower(block) == ("5", "execution_ledger_fill_notices", None)
    assert _final(block) == (None, "broker_terminal_unproven")


def test_a_single_notice_for_the_whole_order_is_still_final() -> None:
    ledger = _ledger(lifecycle="fill", status="accepted", filled=10)
    block = build_kis_exposure(
        intent_snapshot(), [SUBMIT], _rows_evidence(ledger, [_row(10)])
    )
    assert _lower(block) == ("10", "execution_ledger_fill_notices", None)
    assert _final(block) == ("10", None)


def test_the_brokers_cumulative_row_is_the_floor_once_the_ledger_has_one() -> None:
    """The reconciler's row is the authority; the websocket rows it covers repeat it."""
    rows = [_row(4), _row(4), _row(7, AUTHORITY)]
    assert fill_floor_by_order_day(rows, DAY_ORDERS) == {("1001", SENT_DAY): 7}
    ledger = _ledger(lifecycle="pending", filled=7)
    block = build_kis_exposure(
        intent_snapshot(), [SUBMIT], _rows_evidence(ledger, rows)
    )
    assert _lower(block)[0] == "7"


def test_a_websocket_notice_after_the_reconcile_can_raise_the_floor() -> None:
    rows = [_row(7, AUTHORITY), _row(9)]  # a later notice of a real, larger fill
    assert fill_floor_by_order_day(rows, DAY_ORDERS) == {("1001", SENT_DAY): 9}


def test_the_floor_ignores_another_orders_rows_and_never_exceeds_the_sum() -> None:
    other = ("2002", 8, "websocket", SENT_AT)
    rows = [_row(3), _row(6), other]
    floor = fill_floor_by_order_day(rows, DAY_ORDERS)
    assert floor == {("1001", SENT_DAY): 6}
    executed = executed_by_order_day(rows, DAY_ORDERS)
    assert all(floor[order] <= executed[order] for order in floor)


def test_a_floor_larger_than_its_order_is_a_conflict_not_a_bound() -> None:
    ledger = _ledger(lifecycle="pending")
    block = build_kis_exposure(
        intent_snapshot(), [SUBMIT], _rows_evidence(ledger, [_row(11)])
    )
    assert _lower(block) == (None, None, "fill_evidence_conflict")


def test_evidence_without_a_floor_is_an_unknown_never_a_zero() -> None:
    ledger = _ledger(lifecycle="cancelled", status="cancelled", confirmed=True)
    evidence = LedgerEvidence(orders_by_root={"key-00001": (ledger,)})
    assert evidence.fill_floor_by_order_day is None
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), evidence)
    assert _lower(block) == (None, None, "no_ledger_evidence")
    assert _final(block)[0] is None


@pytest.mark.parametrize(
    ("state", "executed", "ledger", "expected"),
    [
        ("cancel", "3", "3", ("3", None)),
        ("cancel", "3", "0", ("0", None)),  # a late ledger: still a valid lower bound
        ("wait", "2", "2", ("2", None)),  # not final, but the notices are real fills
        ("cancel", "0", "0", ("0", None)),
        ("cancel", "3", "5", (None, "fill_evidence_conflict")),  # more than the broker
    ],
)
def test_upbit_lower_bound_is_the_ledger_fills_of_its_own_uuid(
    state: str, executed: str, ledger: str, expected: tuple[Any, Any]
) -> None:
    block = build_upbit_exposure(
        upbit_intent(),
        [child_row("k1")],
        [_order("k1", evidence=(state, executed))],
        {"uuid-1": Decimal(ledger)},
    )
    value, basis, reason = _lower(block)
    assert (value, reason) == expected
    assert basis == ("execution_ledger_fill_notices" if value is not None else None)


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (_order("k1", evidence=None), None),  # a uuid and ledger fills, no broker read
        (_order("k1", mode="shadow"), "shadow_order"),
        # A real shadow child carries no broker uuid and no evidence row.
        (_order("k1", mode="shadow", uuid=None), "shadow_order"),
    ],
)
def test_upbit_lower_bound_without_a_broker_read_or_for_a_shadow(
    order: IntentChildOrder, reason: str | None
) -> None:
    block = build_upbit_exposure(
        upbit_intent(), [child_row("k1")], [order], {"uuid-1": Decimal(2)}
    )
    value, _, got = _lower(block)
    assert got == reason
    assert (value is None) == (reason is not None)


def test_a_shadow_order_names_the_same_reason_in_every_field() -> None:
    """The lower bound agrees with the final quantity and the cancel verdict."""
    block = build_upbit_exposure(
        upbit_intent(),
        [child_row("k1")],
        [_order("k1", mode="shadow", uuid=None)],
        {},
    )
    evidence = block["orders"][0]["cancel_evidence"]
    assert evidence["reason"] == "shadow_order"
    assert evidence["broker_final_filled_qty_reason"] == "shadow_order"
    assert evidence["ledger_filled_qty_lower_bound_reason"] == "shadow_order"


@pytest.mark.parametrize(
    ("state", "executed", "ledger", "expected"),
    [
        # A read that is not final: the ledger may repeat one trade a producer wrote
        # twice, and the broker's own volume at the read caps it.
        ("wait", "2", "5", ("2", None)),
        ("wait", "5", "2", ("2", None)),  # a late ledger stays the smaller figure
        ("cancel", "5", "5", ("5", None)),
    ],
)
def test_upbit_lower_bound_is_capped_by_the_brokers_own_volume(
    state: str, executed: str, ledger: str, expected: tuple[Any, Any]
) -> None:
    block = build_upbit_exposure(
        upbit_intent(),
        [child_row("k1")],
        [_order("k1", evidence=(state, executed))],
        {"uuid-1": Decimal(ledger)},
    )
    value, _, reason = _lower(block)
    assert (value, reason) == expected


def test_upbit_lower_bound_with_no_matching_order_is_null_with_a_reason() -> None:
    block = build_upbit_exposure(upbit_intent(), [child_row("k1")], [], {})
    assert _lower(block) == (None, None, "no_order_evidence")


def test_every_order_states_a_lower_bound_or_a_reason_never_both_and_a_basis() -> None:
    blocks = [
        build_kis_exposure(intent_snapshot(), _cancel_of_submit(), LedgerEvidence()),
        _kis_block(_ledger(lifecycle="cancelled", status="cancelled", confirmed=True)),
        build_upbit_exposure(upbit_intent(), [child_row("k1")], [], {}),
    ]
    for block in blocks:
        for order in block["orders"]:
            evidence = order["cancel_evidence"]
            value = evidence["ledger_filled_qty_lower_bound"]
            reason = evidence["ledger_filled_qty_lower_bound_reason"]
            basis = evidence["ledger_filled_qty_lower_bound_basis"]
            assert (value is None) != (reason is None)
            assert (basis is not None) == (value is not None)


def test_every_listed_order_states_a_value_or_a_reason_never_both() -> None:
    block = build_kis_exposure(intent_snapshot(), _cancel_of_submit(), LedgerEvidence())
    for order in block["orders"]:
        evidence = order["cancel_evidence"]
        assert (evidence["broker_final_filled_qty"] is None) != (
            evidence["broker_final_filled_qty_reason"] is None
        )

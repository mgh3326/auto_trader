"""hk 8793 acceptance item 2 — one child through hk 8701's send path.

The real :class:`SpotDemoOrderService` runs over a fake Binance transport and a fake
ledger (``tests/services/brokers/binance/spot_demo/_mcp_orders_fakes``): there is no
second send implementation to test, only the E1 side around it.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.services.execution_intent_gateway import binance_demo_forwarder as fw
from app.services.execution_intent_gateway.binance_demo_decisions import BinanceFacts
from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
    FakeBinance,
    FakeLedger,
    build_client,
    build_service,
)
from tests.services.execution_intent_gateway.binance_demo_support import (
    NOW,
    binance_intent,
    reduce_intent,
    submit_request,
)

pytestmark = pytest.mark.unit

ENV = {"BINANCE_SPOT_DEMO_ENABLED": "true"}
CLOCK = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, **facts: Any) -> None:
        self.fake = FakeBinance()
        self.ledger = FakeLedger()
        self.service = build_service(
            monkeypatch, self.fake, self.ledger, clock=lambda: CLOCK
        )
        self.facts = BinanceFacts(
            **{
                "latest_plan_version": 4,
                "prior_unsettled": False,
                "executor_owns_plan": False,
                **facts,
            }
        )
        self.monkeypatch = monkeypatch
        self.environment: dict[str, str] = dict(ENV)

    def forwarder(self, *, reconcile: bool = True) -> fw.BinanceDemoForwarder:
        async def facts(_: Any) -> BinanceFacts:
            return self.facts

        return fw.BinanceDemoForwarder(
            service_factory=lambda: self.service,
            facts_before_send=facts,
            client_factory=lambda: build_client(self.monkeypatch, self.fake),
            environment=self.environment,
            clock=lambda: CLOCK,
            reconcile_after_send=reconcile,
        )


async def _account_ref(rig: Rig) -> str:
    ref = await rig.forwarder().current_account_ref()
    assert ref is not None
    return ref


@pytest.mark.asyncio
async def test_a_buy_is_one_ioc_post_with_the_claim_committed_first(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch)
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.accepted and result.broker_order_id == "777"
    assert rig.fake.post_count() == 1
    order = next(iter(rig.fake.orders.values()))
    assert order["timeInForce"] == "IOC" and order["side"] == "BUY"
    assert order["price"] == "50000" and order["origQty"] == "0.002"
    # hk 8701's own order: the row was committed validated+sending at the POST.
    state, meta = rig.fake.at_post[0]
    assert state == "validated" and meta["send_state"] == "sending"
    meta = next(iter(rig.ledger.rows.values())).extra_metadata
    assert meta["idempotency"]  # the E1 child key is part of the order's identity


@pytest.mark.asyncio
async def test_only_a_resting_take_profit_is_gtc(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    ref = await _account_ref(rig)
    resting = reduce_intent(
        plan_account_ref=ref, level_plan_delivery="pre_submit", level_plan_leg="target"
    )
    triggered = reduce_intent(plan_account_ref=ref)
    stop = reduce_intent(
        plan_account_ref=ref, level_plan_delivery="pre_submit", level_plan_leg="stop"
    )
    assert fw.time_in_force(resting) == "GTC"
    assert fw.time_in_force(triggered) == "IOC"
    assert fw.time_in_force(stop) == "IOC"
    assert fw.time_in_force(binance_intent()) == "IOC"


@pytest.mark.asyncio
async def test_an_uncertain_send_is_never_resent(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    rig.fake.post_mode = "timeout"
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    request = submit_request(intent.intent_id)
    first = await rig.forwarder().submit(intent, request, child_id=1)
    assert not first.accepted and first.not_sent_reason is None
    assert first.result["status"] == "uncertain"
    rig.fake.post_mode = "ok"  # a healthy broker is still not asked again
    second = await rig.forwarder().submit(intent, request, child_id=1)
    assert not second.accepted and second.not_sent_reason is None
    assert rig.fake.post_count() == 1


@pytest.mark.asyncio
async def test_a_definite_broker_rejection_is_proven_not_sent(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    rig.fake.post_mode = "reject"
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted
    assert result.not_sent_reason == "lower_guard_refused"


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ({"environment": {}}, "demo_unavailable"),
        ({"facts": {"latest_plan_version": 5}}, "plan_version_stale"),
        ({"facts": {"executor_owns_plan": True}}, "strategy_not_live"),
        (
            {"intent": {"plan_account_ref": "binance_spot_demo:sha256:" + "0" * 64}},
            "account_mismatch",
        ),
    ],
)
@pytest.mark.asyncio
async def test_pre_send_refusals_never_reach_the_broker(
    monkeypatch, edit: dict[str, Any], reason: str
) -> None:
    rig = Rig(monkeypatch)
    if "environment" in edit:
        rig.environment = edit["environment"]
    if "facts" in edit:
        rig.facts = dataclasses.replace(rig.facts, **edit["facts"])
    intent = binance_intent(
        **{"plan_account_ref": await _account_ref(rig), **edit.get("intent", {})}
    )
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted and result.not_sent_reason == reason
    assert rig.fake.post_count() == 0 and rig.ledger.rows == {}


@pytest.mark.asyncio
async def test_an_expired_authorization_is_not_sent(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    intent = binance_intent(plan_account_ref=await _account_ref(rig), expires_at=NOW)
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason == "authorization_expired"
    assert rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_unreadable_facts_never_authorize(monkeypatch) -> None:
    rig = Rig(monkeypatch)

    async def broken(_: Any) -> BinanceFacts:
        raise RuntimeError("db down")

    forwarder = fw.BinanceDemoForwarder(
        service_factory=lambda: rig.service,
        facts_before_send=broken,
        client_factory=lambda: build_client(monkeypatch, rig.fake),
        environment=rig.environment,
        clock=lambda: CLOCK,
    )
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await forwarder.submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason == "strategy_unavailable"
    assert rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_the_fill_is_booked_from_broker_evidence_not_the_submit_answer(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch)
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    sent = await rig.forwarder(reconcile=False).submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    cid = sent.result["client_order_id"]
    row = rig.ledger.rows[cid]
    assert "filled_qty" not in row.extra_metadata  # a submit answer books nothing
    rig.fake.mark_filled(cid, qty="0.002", price="50000")
    booked = await rig.service.reconcile(
        client_order_id=cid, dry_run=False, confirm=True
    )
    assert booked["results"][0]["applied"] is True
    row = rig.ledger.rows[cid]
    assert row.extra_metadata["fill_evidence"]["source"] == "order_query+myTrades"
    assert Decimal(row.extra_metadata["filled_qty"]) == Decimal("0.002")


@pytest.mark.parametrize(
    ("answer", "accepted", "reason"),
    [
        (
            {"submitted": True, "broker_order_id": "9", "status": "submitted"},
            True,
            None,
        ),
        ({"status": "uncertain", "uncertain": True}, False, None),
        ({"error_code": "intent_already_claimed"}, False, None),
        ({"status": "rejected"}, False, "lower_guard_refused"),
        ({"status": "rejected_pre_send"}, False, "lower_guard_refused"),
        ({"error_code": "balance_not_sufficient"}, False, "balance_not_sufficient"),
        ({"weird": True}, False, None),
    ],
)
def test_the_answer_is_mapped_to_what_it_proves(answer, accepted, reason) -> None:
    forwarded = fw.classify_answer(answer)
    assert forwarded.accepted is accepted and forwarded.not_sent_reason == reason

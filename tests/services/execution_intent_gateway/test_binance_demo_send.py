"""hk 8793 acceptance item 2 — one child through hk 8701's send path.

The real :class:`SpotDemoOrderService` runs over a fake Binance transport and a fake
ledger (``tests/services/brokers/binance/spot_demo/_mcp_orders_fakes``): there is no
second send implementation to test, only the E1 side around it.
"""

from __future__ import annotations

import dataclasses
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
        self.claim_owned = True

    async def claim_is_owned(self, *_):
        return self.claim_owned

    def forwarder(self, *, reconcile: bool = True) -> fw.BinanceDemoForwarder:
        async def facts(_: Any, __: str = "") -> BinanceFacts:
            return self.facts

        @asynccontextmanager
        async def hold_facts(*_):
            yield self.facts

        return fw.BinanceDemoForwarder(
            service_factory=lambda: self.service,
            facts_before_send=facts,
            claim_is_owned=self.claim_is_owned,
            hold_send_facts=hold_facts,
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

    async def broken(_: Any, __: str = "") -> BinanceFacts:
        raise RuntimeError("db down")

    @asynccontextmanager
    async def hold_facts(*_):
        pytest.fail("a failed initial read must never reach the final guard")
        yield

    forwarder = fw.BinanceDemoForwarder(
        service_factory=lambda: rig.service,
        facts_before_send=broken,
        claim_is_owned=rig.claim_is_owned,
        hold_send_facts=hold_facts,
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


# ------------------------------------------------ review findings (mergewake)
@pytest.mark.asyncio
async def test_the_client_order_id_is_a_function_of_the_child_key_only(
    monkeypatch,
) -> None:
    from app.services.execution_intent_gateway.binance_demo_ids import (
        e1_client_order_id,
    )

    ids = []
    for clock in (
        CLOCK,
        datetime(2026, 12, 13, 0, 0, 1, tzinfo=UTC),
    ):  # across UTC midnight
        rig = Rig(monkeypatch)
        rig.service = build_service(
            monkeypatch, rig.fake, rig.ledger, clock=lambda c=clock: c
        )

        async def facts(_: Any, __: str = "", r: Rig = rig) -> BinanceFacts:
            return r.facts

        @asynccontextmanager
        async def hold_facts(*_, r: Rig = rig):
            yield r.facts

        forwarder = fw.BinanceDemoForwarder(
            service_factory=lambda r=rig: r.service,
            facts_before_send=facts,
            claim_is_owned=rig.claim_is_owned,
            hold_send_facts=hold_facts,
            client_factory=lambda r=rig: build_client(monkeypatch, r.fake),
            environment=rig.environment,
            clock=lambda c=clock: c,
            reconcile_after_send=False,
        )
        intent = binance_intent(
            plan_account_ref=await _account_ref(rig),
            expires_at=NOW + timedelta(days=2),
        )
        request = submit_request(intent.intent_id)
        result = await forwarder.submit(intent, request, child_id=1)
        ids.append(result.result["client_order_id"])
        assert ids[-1] == e1_client_order_id(request.idempotency_key)
    assert ids[0] == ids[1]


class GuardRig(Rig):
    """A rig whose facts and E1 row state can change after the first read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.later: BinanceFacts | None = None
        self.sending = True
        self.send_lock_held = False

    def forwarder(self, *, reconcile: bool = True) -> fw.BinanceDemoForwarder:
        async def facts(_: Any, __: str = "") -> BinanceFacts:
            return self.facts

        @asynccontextmanager
        async def hold_facts(*_):
            self.send_lock_held = True
            try:
                yield (self.later or self.facts) if self.sending else None
            finally:
                self.send_lock_held = False

        return fw.BinanceDemoForwarder(
            service_factory=lambda: self.service,
            facts_before_send=facts,
            claim_is_owned=self.claim_is_owned,
            hold_send_facts=hold_facts,
            client_factory=lambda: build_client(self.monkeypatch, self.fake),
            environment=self.environment,
            clock=lambda: CLOCK,
            reconcile_after_send=reconcile,
        )


@pytest.mark.parametrize("post_mode", ["ok", "timeout"])
@pytest.mark.asyncio
async def test_send_authority_stays_locked_during_post_and_is_released(
    monkeypatch, post_mode
) -> None:
    rig = GuardRig(monkeypatch)
    rig.fake.post_mode = post_mode
    observed = []
    handler = rig.fake.handler

    def observe(request):
        if request.method == "POST" and request.url.path.startswith("/api/v3/order"):
            observed.append((request.url.path, rig.send_lock_held))
        return handler(request)

    monkeypatch.setattr(rig.fake, "handler", observe)
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.accepted is (post_mode == "ok")
    assert observed == [("/api/v3/order/test", False), ("/api/v3/order", True)]
    assert not rig.send_lock_held


@pytest.mark.parametrize(
    ("later", "reason"),
    [
        (BinanceFacts(5, False, False), "plan_version_stale"),  # superseded in flight
        (BinanceFacts(4, False, False, in_current_batch=False), "plan_version_stale"),
        (BinanceFacts(4, False, False, strategy_authorized=False), "strategy_not_live"),
    ],
)
@pytest.mark.asyncio
async def test_a_change_during_the_lower_preflight_never_reaches_the_post(
    monkeypatch, later, reason
) -> None:
    rig = GuardRig(monkeypatch)
    rig.later = later
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted
    assert result.result["status"] == "rejected_pre_send"
    assert rig.fake.post_count() == 0
    row = next(iter(rig.ledger.rows.values()))
    assert row.lifecycle_state == "cancelled"  # claimed, then released as unsent
    assert row.extra_metadata["reject_stage"] == "pre_send_guard"
    assert result.not_sent_reason is not None  # proven unsent in the E1 journal


@pytest.mark.asyncio
async def test_a_sender_whose_child_was_released_cannot_post(monkeypatch) -> None:
    rig = GuardRig(monkeypatch)
    rig.sending = False  # the resolver released the row as unsent
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted and rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_a_sender_released_before_claim_cannot_create_a_ledger_row(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch)
    rig.claim_owned = False
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason is not None
    assert not rig.ledger.rows and rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_hk_8701_without_a_guard_or_id_is_unchanged(monkeypatch) -> None:
    """The additive parameters default to hk 8701's own behavior."""
    fake, ledger = FakeBinance(), FakeLedger()
    service = build_service(monkeypatch, fake, ledger, clock=lambda: CLOCK)
    order = {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "order_type": "LIMIT",
        "qty": Decimal("0.001"),
        "price": Decimal("50000"),
    }
    preview = await service.preview(**order)
    sent = await service.submit(
        **order, approval_hash=preview["approval_hash"], dry_run=False, confirm=True
    )
    assert sent["success"] and sent["client_order_id"].startswith("bdm-")
    assert fake.post_count() == 1


@pytest.mark.asyncio
async def test_root_claim_releases_the_preliminary_ledger_transaction(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch)
    reserve_root = rig.ledger.reserve_root_planned

    async def reserve_after_lookup_closes(**kwargs):
        assert "rollback" in rig.ledger.events
        return await reserve_root(**kwargs)

    monkeypatch.setattr(rig.ledger, "reserve_root_planned", reserve_after_lookup_closes)
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.accepted


@pytest.mark.asyncio
async def test_split_e1_reductions_close_the_filled_root_only_after_both_fills(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch, remaining_proven=Decimal("0.002"))
    account = await _account_ref(rig)
    buy = binance_intent(plan_account_ref=account)
    target = reduce_intent(plan_account_ref=account, limit_price_krw=50_000 * 10**8)
    stop = dataclasses.replace(target, level_plan_leg="stop")
    forwarder = rig.forwarder(reconcile=False)

    async def fill(intent, key, quantity):
        request = submit_request(intent.intent_id, "lps:" + key * 32).model_copy(
            update={"quantity_decimal": quantity}
        )
        result = await forwarder.submit(intent, request, child_id=1)
        assert result.accepted
        cid = result.result["client_order_id"]
        rig.fake.mark_filled(
            cid,
            qty=quantity,
            price="50000",
            commission_asset="BTC" if intent.side == "buy" else "USDT",
        )
        if intent.side == "buy":
            rig.fake.trades[-1]["commission"] = "0.000011"
        response = await rig.service.reconcile(
            client_order_id=cid, dry_run=False, confirm=True
        )
        assert response["results"][0]["action"] == "record_filled"
        return cid

    root = await fill(buy, "a", "0.002")
    assert Decimal(
        rig.ledger.rows[root].extra_metadata["base_net_quantity"]
    ) == Decimal("0.001989")
    await fill(target, "b", "0.001")
    assert rig.ledger.rows[root].lifecycle_state == "filled"
    await fill(stop, "c", "0.00098")
    assert rig.ledger.rows[root].lifecycle_state == "closed"


@pytest.mark.asyncio
async def test_manual_sell_cannot_close_an_e1_root(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    buy = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder(reconcile=False).submit(
        buy, submit_request(buy.intent_id), child_id=1
    )
    cid = result.result["client_order_id"]
    rig.fake.mark_filled(cid, qty="0.002", price="50000")
    await rig.service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    order = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "order_type": "LIMIT",
        "qty": Decimal("0.001"),
        "price": Decimal("50000"),
        "intent_key": "manual",
    }
    approval = await rig.service.preview(**order)
    denied = await rig.service.submit(
        **order, approval_hash=approval["approval_hash"], dry_run=False, confirm=True
    )
    assert denied["error_code"] == "e1_root_not_manual"
    assert rig.fake.post_count() == 1


@pytest.mark.asyncio
async def test_late_manual_root_refuses_post_with_the_closed_reason(
    monkeypatch,
) -> None:
    rig = GuardRig(monkeypatch)
    rig.later = dataclasses.replace(rig.facts, symbol_has_manual_root=True)
    intent = binance_intent(plan_account_ref=await _account_ref(rig))
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason == "binance_demo_symbol_has_manual_root"
    assert rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_e1_reduce_with_no_open_buy_does_not_become_a_new_root(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch, remaining_proven=Decimal("0.002"))
    sell = reduce_intent(
        plan_account_ref=await _account_ref(rig), limit_price_krw=50_000 * 10**8
    )
    result = await rig.forwarder().submit(
        sell, submit_request(sell.intent_id), child_id=1
    )
    assert result.result["error_code"] == "quantity_cap_exceeded"
    assert not rig.ledger.rows and rig.fake.post_count() == 0

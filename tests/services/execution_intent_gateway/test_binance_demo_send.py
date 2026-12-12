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
    make_row,
)
from tests.services.execution_intent_gateway.binance_demo_support import (
    NOW,
    ROOT_ID,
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
                "buys_enabled": True,
                "remaining_proven": Decimal("0.002"),
                **facts,
            }
        )
        self.monkeypatch = monkeypatch
        self.environment: dict[str, str] = dict(ENV)
        self.claim_owned = True

    async def authorize_claim(self, *_):
        return None if self.claim_owned else "claim_ownership_lost"

    def forwarder(self, *, reconcile: bool = True) -> fw.BinanceDemoForwarder:
        async def facts(_: Any, __: str = "") -> BinanceFacts:
            return self.facts

        @asynccontextmanager
        async def hold_facts(*_):
            yield self.facts

        return fw.BinanceDemoForwarder(
            service_factory=lambda: self.service,
            facts_before_send=facts,
            authorize_claim=self.authorize_claim,
            hold_send_facts=hold_facts,
            client_factory=lambda: build_client(self.monkeypatch, self.fake),
            environment=self.environment,
            clock=lambda: CLOCK,
            reconcile_after_send=reconcile,
        )


async def _account_ref(rig: Rig) -> str:
    ref = await rig.forwarder().current_account_ref()
    assert ref is not None
    if ROOT_ID not in rig.ledger.rows:
        from app.services.brokers.binance.spot_demo.mcp_orders import METADATA_SOURCE

        instrument_id = await rig.ledger.resolve_or_create_instrument(
            venue="binance",
            product="spot",
            venue_symbol="BTCUSDT",
            base_asset="BTC",
            quote_asset="USDT",
        )
        rig.ledger.seed(
            make_row(
                client_order_id=ROOT_ID,
                lifecycle_state="filled",
                broker_order_id="999",
                instrument_id=instrument_id,
                qty=Decimal("0.002"),
                extra_metadata={
                    "source": METADATA_SOURCE,
                    "e1_claim": True,
                    "base_net_quantity": "0.002",
                    "credential_fingerprint": ref.split(":", 1)[1],
                },
            )
        )
    return ref


@pytest.mark.asyncio
async def test_root_bound_exit_commits_claim_before_one_ioc_post(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
    request = submit_request(intent.intent_id)
    sent = await rig.forwarder(reconcile=False).submit(intent, request, child_id=17)
    assert sent.accepted and rig.fake.post_count() == 1
    cid = sent.result["client_order_id"]
    assert rig.fake.orders[cid]["timeInForce"] == "IOC"
    assert rig.fake.orders[cid]["side"] == "SELL"
    state, meta = rig.fake.at_post[0]
    assert state == "validated" and meta["send_state"] == "sending"
    assert meta["execution_intent_id"] == str(intent.intent_id)
    assert meta["execution_child_id"] == 17
    assert meta["execution_child_key"] == request.idempotency_key
    assert rig.ledger.rows[cid].parent_client_order_id == ROOT_ID


@pytest.mark.asyncio
async def test_resting_exit_never_sends(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    account = await _account_ref(rig)
    intent = reduce_intent(plan_account_ref=account, level_plan_delivery="pre_submit")
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason == "delivery_not_applicable"
    assert rig.fake.post_count() == 0
    assert set(rig.ledger.rows) == {ROOT_ID}


@pytest.mark.parametrize(("free", "sent"), [("100", True), ("99.99", False)])
@pytest.mark.asyncio
async def test_buy_rechecks_quote_cash_for_full_notional_at_send(
    monkeypatch, free, sent
) -> None:
    rig = Rig(monkeypatch)
    forwarder = rig.forwarder(reconcile=False)
    intent = binance_intent(plan_account_ref=await forwarder.current_account_ref())
    handler = rig.fake.handler

    def set_cash_after_order_test(request):
        response = handler(request)
        if request.url.path == "/api/v3/order/test":
            rig.fake.balances["USDT"] = (free, "0")
        return response

    monkeypatch.setattr(rig.fake, "handler", set_cash_after_order_test)
    result = await forwarder.submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.accepted is sent
    assert rig.fake.post_count() == int(sent)
    if not sent:
        assert result.not_sent_reason == "balance_not_sufficient"


@pytest.mark.asyncio
async def test_buy_cutover_is_rechecked_before_the_signed_order_post(monkeypatch):
    rig = Rig(monkeypatch)
    forwarder = rig.forwarder(reconcile=False)
    intent = binance_intent(plan_account_ref=await forwarder.current_account_ref())
    handler = rig.fake.handler

    def close_cutover_after_order_test(request):
        response = handler(request)
        if request.url.path == "/api/v3/order/test":
            rig.facts = dataclasses.replace(rig.facts, buys_enabled=False)
        return response

    monkeypatch.setattr(rig.fake, "handler", close_cutover_after_order_test)
    result = await forwarder.submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted and rig.fake.post_count() == 0
    assert result.result["reason"] == "binance_demo_buys_disabled"
    assert result.not_sent_reason == "demo_unavailable"


@pytest.mark.asyncio
async def test_an_uncertain_send_is_never_resent(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    rig.fake.post_mode = "timeout"
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8,
        **{"plan_account_ref": await _account_ref(rig), **edit.get("intent", {})},
    )
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted and result.not_sent_reason == reason
    assert rig.fake.post_count() == 0 and set(rig.ledger.rows) == {ROOT_ID}


@pytest.mark.asyncio
async def test_an_expired_authorization_is_not_sent(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8,
        plan_account_ref=await _account_ref(rig),
        expires_at=NOW,
    )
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
        authorize_claim=rig.authorize_claim,
        hold_send_facts=hold_facts,
        client_factory=lambda: build_client(monkeypatch, rig.fake),
        environment=rig.environment,
        clock=lambda: CLOCK,
    )
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
        ({"error_code": "future_unknown_status"}, False, None),
        ({"error_code": "exposure_slot_taken"}, False, "lower_guard_refused"),
    ],
)
def test_the_answer_is_mapped_to_what_it_proves(answer, accepted, reason) -> None:
    from app.core.binance_demo_lifecycle import OperationState
    from app.services.brokers.binance.spot_demo.mcp_orders import SpotDemoOrderService

    receipt = SpotDemoOrderService._operation_receipt(answer)
    assert (receipt.state is OperationState.ACCEPTED) is accepted
    if receipt.state is OperationState.NOT_SENT:
        assert fw.not_sent_reason(receipt.reason) == reason
    else:
        assert reason is None


# ------------------------------------------------ review findings (mergewake)
@pytest.mark.asyncio
async def test_the_client_order_id_is_a_function_of_the_child_key_only(
    monkeypatch,
) -> None:
    from app.core.binance_demo_ids import (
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
            authorize_claim=rig.authorize_claim,
            hold_send_facts=hold_facts,
            client_factory=lambda r=rig: build_client(monkeypatch, r.fake),
            environment=rig.environment,
            clock=lambda c=clock: c,
            reconcile_after_send=False,
        )
        intent = reduce_intent(
            limit_price_krw=50_000 * 10**8,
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
            authorize_claim=self.authorize_claim,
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert not result.accepted
    assert result.result["status"] == "rejected_pre_send"
    assert rig.fake.post_count() == 0
    row = next(row for key, row in rig.ledger.rows.items() if key != ROOT_ID)
    assert row.lifecycle_state == "cancelled"  # claimed, then released as unsent
    assert row.extra_metadata["reject_stage"] == "pre_send_guard"
    assert result.not_sent_reason is not None  # proven unsent in the E1 journal


@pytest.mark.asyncio
async def test_a_sender_whose_child_was_released_cannot_post(monkeypatch) -> None:
    rig = GuardRig(monkeypatch)
    rig.sending = False  # the resolver released the row as unsent
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
    result = await rig.forwarder().submit(
        intent, submit_request(intent.intent_id), child_id=1
    )
    assert result.not_sent_reason is not None
    assert set(rig.ledger.rows) == {ROOT_ID} and rig.fake.post_count() == 0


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
async def test_split_e1_reductions_close_the_filled_root_only_after_both_fills(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch, remaining_proven=Decimal("0.002"))
    account = await _account_ref(rig)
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

    root = ROOT_ID
    rig.ledger.rows[root].extra_metadata["base_net_quantity"] = "0.001989"
    await fill(target, "b", "0.001")
    assert rig.ledger.rows[root].lifecycle_state == "filled"
    await fill(stop, "c", "0.00098")
    assert rig.ledger.rows[root].lifecycle_state == "closed"


@pytest.mark.asyncio
async def test_manual_sell_cannot_close_an_e1_root(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    await _account_ref(rig)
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
    assert rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_late_manual_root_refuses_post_with_the_closed_reason(
    monkeypatch,
) -> None:
    rig = GuardRig(monkeypatch)
    rig.later = dataclasses.replace(rig.facts, symbol_has_manual_root=True)
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8, plan_account_ref=await _account_ref(rig)
    )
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
    account = await rig.forwarder().current_account_ref()
    assert account is not None
    sell = reduce_intent(plan_account_ref=account, limit_price_krw=50_000 * 10**8)
    result = await rig.forwarder().submit(
        sell, submit_request(sell.intent_id), child_id=1
    )
    assert result.result["error_code"] == "quantity_cap_exceeded"
    assert not rig.ledger.rows and rig.fake.post_count() == 0


@pytest.mark.asyncio
async def test_spot_admission_refuses_exit_above_bound_entry_ceiling(
    monkeypatch,
) -> None:
    rig = Rig(monkeypatch)
    account = await _account_ref(rig)
    rig.ledger.rows[ROOT_ID].exit_price_ceiling = Decimal("52000")
    intent = reduce_intent(plan_account_ref=account, limit_price_krw=50_000 * 10**8)
    request = submit_request(intent.intent_id).model_copy(
        update={"quantity_decimal": "0.001", "limit_price_usdt": "52001"}
    )
    result = await rig.forwarder().submit(intent, request, child_id=1)
    assert result.not_sent_reason == "price_outside_bound"
    assert set(rig.ledger.rows) == {ROOT_ID}
    assert rig.fake.post_count() == 0

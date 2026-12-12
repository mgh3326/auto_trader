"""hk 8793 acceptance items 1-3 end to end without a network.

* the gateway path: a child is journaled before any send, the forwarder sends once,
  and the outcome is recorded (accepted / uncertain / not_sent) in the E1 journal;
* the issue route function: the Decision A wire (decimal USDT strings).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from app.services.execution_intent_gateway.binance_demo_decisions import BinanceFacts
from app.services.execution_intent_gateway.binance_demo_gateway import (
    BinanceDemoGatewayPath,
)
from app.services.execution_intent_gateway.binance_demo_store import BinanceReservation
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.level_plan_issue_http import (
    BinanceDemoIssueDeps,
    IssueBody,
    IssueDeps,
    issue_version,
)
from tests.services.execution_intent_gateway.binance_demo_support import (
    NOW,
    FakeReads,
    FakeSource,
    FakeWriter,
    binance_intent,
    plan_row,
    reduce_plan_row,
    submit_request,
)

pytestmark = pytest.mark.unit


class MemoryStore:
    """Keeps the reserve contract of ``BinanceDemoStore``: the row exists before the
    decision returns, and a known key replays."""

    def __init__(self, intent: IntentSnapshot, facts: BinanceFacts) -> None:
        self.intent = intent
        self.facts = facts
        self.children: dict[str, ChildSnapshot] = {}
        self.events: list[str] = []
        self._next = 1

    async def account_of(self, intent_id: UUID) -> str | None:
        return self.intent.account

    async def read_intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return self.intent

    async def reserve(
        self, request: Any, *, request_digest: str, decide: Any, now_fn: Any
    ) -> BinanceReservation:
        known = self.children.get(request.idempotency_key)
        if known is not None:
            if known.request_digest != request_digest:
                return BinanceReservation(conflict=True)
            return BinanceReservation(child=known, is_new=False)
        decision = decide(self.intent, list(self.children.values()), self.facts)
        if not decision.journal:
            return BinanceReservation(
                intent=self.intent,
                decision=decision,
                refusal_without_row=decision.refusal,
            )
        state = ChildState.REFUSED if decision.refusal else ChildState.SENDING
        child = ChildSnapshot(
            child_id=self._next,
            idempotency_key=request.idempotency_key,
            request_digest=request_digest,
            action="submit",
            target_idempotency_key=None,
            quantity=None,
            limit_price_krw=request.limit_price_e8,
            state=state,
            refusal_reason=decision.reason if decision.refusal else None,
            broker_order_id=None,
            quantity_decimal=None,
            result=None,
            created_at=now_fn(),
        )
        self._next += 1
        self.children[request.idempotency_key] = child
        self.events.append(f"journal:{state.value}")
        return BinanceReservation(
            intent=self.intent, child=child, is_new=True, decision=decision
        )

    async def finish(
        self,
        child_id: int,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        now: datetime,
        refusal_reason: str | None = None,
    ) -> bool:
        self.events.append(f"finish:{state.value}")
        for key, child in self.children.items():
            if child.child_id == child_id and child.state is ChildState.SENDING:
                self.children[key] = replace(
                    child,
                    state=state,
                    broker_order_id=broker_order_id,
                    result=result,
                    refusal_reason=refusal_reason,
                )
                return True
        return False


class Forwarder:
    def __init__(self, store: MemoryStore, result: ForwardResult | Exception) -> None:
        self.store = store
        self.result = result
        self.calls = 0
        self.journal_at_call: list[str] = []

    async def submit(self, intent, request, *, child_id):
        self.calls += 1
        self.journal_at_call = list(self.store.events)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


FACTS = BinanceFacts(
    latest_plan_version=4, prior_unsettled=False, executor_owns_plan=False
)


def _path(forward: ForwardResult | Exception, *, facts: BinanceFacts = FACTS):
    store = MemoryStore(binance_intent(), facts)
    forwarder = Forwarder(store, forward)
    path = BinanceDemoGatewayPath(store=store, forwarder=forwarder, clock=lambda: NOW)
    return path, store, forwarder


@pytest.mark.asyncio
async def test_the_row_is_journaled_before_the_one_send_and_the_outcome_recorded() -> (
    None
):
    path, store, forwarder = _path(
        ForwardResult(
            accepted=True, broker_order_id="777", result={"status": "submitted"}
        )
    )
    request = submit_request(store.intent.intent_id)
    outcome = await path.handle(request)
    assert outcome.status == "accepted" and outcome.broker_order_id == "777"
    assert forwarder.journal_at_call == ["journal:sending"]  # committed first
    assert store.events == ["journal:sending", "finish:accepted"]
    again = await path.handle(request)  # the same key replays, never resends
    assert again.replayed and forwarder.calls == 1


@pytest.mark.asyncio
async def test_an_unknown_result_is_uncertain_and_a_raise_is_too() -> None:
    path, store, forwarder = _path(
        ForwardResult(
            accepted=False, broker_order_id=None, result={"status": "uncertain"}
        )
    )
    assert (
        await path.handle(submit_request(store.intent.intent_id))
    ).status == "uncertain"
    path, store, forwarder = _path(RuntimeError("boom"))
    outcome = await path.handle(submit_request(store.intent.intent_id))
    assert outcome.status == "uncertain" and forwarder.calls == 1


@pytest.mark.asyncio
async def test_unconfirmed_claim_stays_sending_for_recovery() -> None:
    path, store, forwarder = _path(
        ForwardResult(False, None, {"error_code": "claim_unconfirmed"})
    )
    request = submit_request(store.intent.intent_id)
    assert (await path.handle(request)).status == "sending"
    assert store.children[request.idempotency_key].state is ChildState.SENDING
    assert (await path.handle(request)).replayed and forwarder.calls == 1


@pytest.mark.asyncio
async def test_a_proven_unsent_child_is_recorded_not_sent_with_its_reason() -> None:
    path, store, _ = _path(
        ForwardResult(
            accepted=False,
            broker_order_id=None,
            result={},
            not_sent_reason="demo_unavailable",
        )
    )
    outcome = await path.handle(submit_request(store.intent.intent_id))
    assert outcome.status == "refused" and outcome.reason == "demo_unavailable"
    child = next(iter(store.children.values()))
    assert child.state is ChildState.NOT_SENT


@pytest.mark.asyncio
async def test_a_refusal_at_reservation_never_reaches_the_forwarder() -> None:
    path, store, forwarder = _path(
        ForwardResult(accepted=True, broker_order_id="1", result={}),
        facts=BinanceFacts(5, False, False),
    )
    outcome = await path.handle(submit_request(store.intent.intent_id))
    assert outcome.status == "refused" and outcome.reason == "plan_version_stale"
    assert forwarder.calls == 0


@pytest.mark.asyncio
async def test_without_a_forwarder_nothing_is_sent() -> None:
    store = MemoryStore(binance_intent(), FACTS)
    path = BinanceDemoGatewayPath(store=store, forwarder=None, clock=lambda: NOW)
    outcome = await path.handle(submit_request(store.intent.intent_id))
    assert outcome.status == "refused" and store.children == {}


# ------------------------------------------------------------------ issue route
def _deps(
    reads: FakeReads | None = None, writer: FakeWriter | None = None, row: Any = None
) -> tuple[IssueDeps, FakeWriter]:
    writer = writer or FakeWriter()
    row = row or plan_row()

    class Source(FakeSource):
        async def plan(self, plan_id: int):
            return row

    binance = BinanceDemoIssueDeps(
        source=Source(), reads=reads or FakeReads(), writer=writer
    )
    deps = IssueDeps(
        source=Source(),
        evidence=None,
        writer=None,
        funding=None,  # type: ignore[arg-type]
        cancel=None,
        account_ref=lambda: None,
        reduce_quantities=None,  # type: ignore[arg-type]
        clock=lambda: NOW,
        binance_demo=binance,
    )
    return deps, writer


@pytest.mark.asyncio
async def test_the_issue_answer_is_decimal_usdt_strings_per_decision_a() -> None:
    deps, writer = _deps()
    answer = await issue_version(deps, plan_id=9, version=4, body=IssueBody())
    (entry,) = answer["intents"]
    assert entry["status"] == "issued"
    assert entry["limit_price_usdt"] == "50000"
    assert entry["order_price_usdt"] == "50000"
    assert entry["max_quantity"] == entry["max_quantity_decimal"] == "0.00212000"
    assert entry["journal_key"] == f"lps:{entry['intent_id']}"
    assert len(writer.stored) == 1


@pytest.mark.asyncio
async def test_a_refusal_is_a_closed_code_and_stores_nothing() -> None:
    deps, writer = _deps(reads=FakeReads(authorized=False))
    answer = await issue_version(deps, plan_id=9, version=4, body=IssueBody())
    assert answer["intents"][0]["reason"] == "strategy_not_live"
    assert writer.stored == []


@pytest.mark.asyncio
async def test_a_reduce_row_issues_per_leg_with_the_trigger_quote() -> None:
    from app.services.execution_intent_gateway.level_plan_issue_http import LegBody

    deps, writer = _deps(row=reduce_plan_row())
    body = IssueBody.model_validate(
        {
            "delivery": "trigger",
            "legs": [
                {
                    "leg": "target",
                    "quote": {
                        "session": "crypto_24h",
                        "venue": "BINANCE",
                        "observed_at": NOW.isoformat(),
                        "best_bid": "52100",
                        "bid_depth": "1",
                    },
                }
            ],
        }
    )
    assert isinstance(body.legs[0], LegBody)
    answer = await issue_version(deps, plan_id=9, version=4, body=body)
    (entry,) = answer["intents"]
    assert entry["status"] == "issued" and entry["order_price_usdt"] == "52000"
    assert writer.stored[0].side == "sell"


@pytest.mark.asyncio
async def test_without_binance_deps_a_binance_row_is_refused() -> None:
    deps, _ = _deps()
    deps = replace(deps, binance_demo=None)
    answer = await issue_version(deps, plan_id=9, version=4, body=IssueBody())
    assert answer["intents"][0]["reason"] == "strategy_unavailable"

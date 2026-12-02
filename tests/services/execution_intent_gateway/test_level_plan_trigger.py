"""hk 8004 — the mock proof for level plan intents, through the real gateway.

The real :class:`IntentGateway`, the real ``KisMockForwarder`` submit/cancel (the
broker functions replaced by a spy), the real issuer and the real v3 rules run;
only the stores are in memory. What is proven here:

* the same trigger delivered twice, and a reconnect redelivery, sends once (the
  E1 journal key is reused and its first answer replayed);
* a trigger re-detected under another key cannot send a second order;
* a superseded version issues nothing, and an intent issued before a newer
  version arrived cannot send either (at reservation and at pre-send);
* an existing order is read from the journal and the ledger before it is
  cancelled, and the replacement waits for the ledger to settle it.

The SQL guard, readers and CHECKs run in CI (``test_level_plan_intent_db.py``).
"""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from typing import Any

import pytest

from app.schemas.execution_intent import CancelChild, SubmitChild
from app.services.execution_intent_gateway import kis_mock_forwarder as forwarder_module
from app.services.execution_intent_gateway.decisions import IntentSnapshot
from app.services.execution_intent_gateway.gateway import ForwardResult, IntentGateway
from app.services.execution_intent_gateway.kis_mock_forwarder import (
    KisMockForwarder,
    followup_refusal,
    order_correlation_id,
)
from app.services.execution_intent_gateway.level_plan_funding import Funding
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    LevelPlanRefused,
    cancel_key,
    issue_level_plan_intent,
    submit_key,
    trigger_child,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryWriter,
    fake_close,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.support import ENABLED, FakeKillSwitch
from tests.services.execution_intent_gateway.test_plan_version import (
    BrokerSpy,
    MemoryFacts,
    MemoryPlan,
    MemoryPlanGuard,
    V3MemoryStore,
)

pytestmark = pytest.mark.unit


class LevelFacts(MemoryFacts):
    """``MemoryFacts`` whose latest version, for a level plan intent, is the
    newest ``public.level_plans`` version of the symbol (what the SQL facts read).
    """

    def __init__(self, plan: MemoryPlan, store: V3MemoryStore, table: LevelTable):
        super().__init__(plan, store)
        self.table = table

    async def latest_change_seq(self, session: Any, intent: IntentSnapshot) -> Any:
        if intent.level_plan_id is not None:
            return self.table.latest("kr", intent.symbol)
        return await super().latest_change_seq(session, intent)


class World:
    spy: BrokerSpy
    table: LevelTable
    store: V3MemoryStore
    facts: LevelFacts
    guard: MemoryPlanGuard
    gateway: IntentGateway
    evidence: FakeEvidence
    writer: MemoryWriter
    source: FakeSource
    events: list[str]
    funding: Funding

    def new_gateway(self) -> IntentGateway:
        """A gateway of a process that started after a reconnect: the same
        journal and guard, none of the old process's memory.
        """
        return IntentGateway(
            store=self.store,
            forwarders={"kis_mock": KisMockForwarder(journal=self.store)},
            kill_switch=FakeKillSwitch(),
            environment=ENABLED,
            clock=lambda: NOW,
            plan_guard=self.guard,
        )

    async def issue(self, plan_id: int = 90001, *, cancel: bool = True) -> Any:
        async def send_cancel(child: CancelChild) -> Any:
            return await self.gateway.handle(child, confirm=True)

        return await issue_level_plan_intent(
            self.source,
            self.evidence,
            self.writer,
            request=IssueRequest(plan_id=plan_id, position=0, account_ref=ACCOUNT),
            now=NOW,
            funding=self.funding,
            cancel=send_cancel if cancel else None,
            session_close=fake_close,
        )

    def settle(self, root: str, order_no: str, *, filled: int = 0) -> None:
        """The broker confirmed the cancel and the ledger reconciled it."""
        self.evidence.settled(root, order_no, filled=filled)
        self.facts.terminal[root] = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    import app.mcp_server.tooling.order_execution as order_execution
    import app.mcp_server.tooling.orders_modify_cancel as modify_cancel

    spy = BrokerSpy()
    monkeypatch.setattr(order_execution, "_place_order_impl", spy.place)
    monkeypatch.setattr(modify_cancel, "cancel_order_impl", spy.cancel)

    w = World()
    w.events = []
    w.spy = spy
    w.table = LevelTable(plan_row())
    plan = MemoryPlan()
    w.store = V3MemoryStore(events=w.events)
    w.facts = LevelFacts(plan, w.store, w.table)
    w.facts.terminal = defaultdict(bool)  # type: ignore[assignment]
    w.guard = MemoryPlanGuard(plan, w.facts)
    w.store.guard = w.guard
    w.gateway = w.new_gateway()
    w.evidence = FakeEvidence(events=w.events)
    w.writer = MemoryWriter(w.store, events=w.events)
    w.source = FakeSource(w.table, w.store, events=w.events)
    w.funding = make_funding()

    async def with_precondition(
        self: Any,
        intent: Any,
        *,
        target_key: str,
        broker_order_id: str,
        send: Any,
        **_: Any,
    ) -> Any:
        """``KisMockForwarder._with_capability`` without the writer lease.

        The capability itself needs the mock runner singleton, but its first gate
        is the real ``followup_refusal`` over the journal and the ledger row, so
        that part runs for real: a cancel it refuses sends nothing and is
        journaled uncertain, exactly as in production.
        """
        journal = await self._journal.read_intent_journal(intent.intent_id)
        ledger_order = _forwarder_ledger_order(w, intent, journal, broker_order_id)
        refusal = followup_refusal(
            intent,
            journal=journal,
            target_key=target_key,
            broker_order_id=broker_order_id,
            ledger_order=ledger_order,
        )
        if refusal is not None:
            return ForwardResult(
                accepted=False,
                broker_order_id=None,
                result={"success": False, "reason_code": refusal.value},
            )
        return await send()

    monkeypatch.setattr(
        forwarder_module.KisMockForwarder, "_with_capability", with_precondition
    )
    return w


def _forwarder_ledger_order(
    w: World, intent: Any, journal: Any, broker_order_id: str
) -> dict[str, Any] | None:
    """What ``resolve_mock_order_for_cancel`` would return for this order."""
    from app.mcp_server.tooling.kis_mock_ledger import _derive_shadow_fill

    number = broker_order_id.lstrip("0")
    for root, rows in w.evidence.ledger.items():
        for row in rows:
            if (row.order_no or "").lstrip("0") != number:
                continue
            ordered = next(
                (
                    child.quantity
                    for child in (journal.children if journal else ())
                    if child.idempotency_key == root and child.quantity
                ),
                0,
            )
            detail = (
                {}
                if row.filled_qty is None
                else {"attributed_fill_qty": row.filled_qty}
            )
            _, remaining, _ = _derive_shadow_fill(
                SimpleNamespace(
                    lifecycle_state=row.lifecycle_state, last_reconcile_detail=detail
                ),
                float(ordered),
            )
            return {
                "symbol": intent.symbol,
                "side": intent.side,
                "instrument_type": "equity_kr",
                "lifecycle_state": row.lifecycle_state,
                "correlation_id": order_correlation_id(root),
                "remaining_quantity": remaining,
            }
    return None


def _places(world: World) -> list[str]:
    return [s for s in world.spy.sends if s.startswith("place:")]


def _cancels(world: World) -> list[str]:
    return [s for s in world.spy.sends if s.startswith("cancel:")]


# --- duplicate and reconnect --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_trigger_delivered_twice_sends_once(world: World) -> None:
    issued = await world.issue()
    child = trigger_child(issued.snapshot)

    first = await world.gateway.handle(child, confirm=True)
    second = await world.gateway.handle(child, confirm=True)

    assert first.status == "accepted" and first.replayed is False
    assert second.status == "accepted" and second.replayed is True
    assert second.child_id == first.child_id
    assert len(_places(world)) == 1
    assert [c.idempotency_key for c in world.store.children] == [child.idempotency_key]


@pytest.mark.asyncio
async def test_a_redelivered_trigger_that_runs_the_issuer_again_still_sends_once(
    world: World,
) -> None:
    first_issue = await world.issue()
    child = trigger_child(first_issue.snapshot)
    await world.gateway.handle(child, confirm=True)

    again = await world.issue()  # the redelivery reaches the issuer too
    assert again.created is False and again.intent_id == first_issue.intent_id
    assert trigger_child(again.snapshot) == child
    replay = await world.gateway.handle(trigger_child(again.snapshot), confirm=True)

    assert replay.status == "accepted" and replay.replayed is True
    assert len(_places(world)) == 1
    assert len(world.writer.stored) == 1


@pytest.mark.asyncio
async def test_a_reconnect_replay_in_a_new_process_sends_once(world: World) -> None:
    issued = await world.issue()
    child = trigger_child(issued.snapshot)
    first = await world.gateway.handle(child, confirm=True)
    assert first.status == "accepted"

    # The watcher reconnects: a new gateway process, the same journal. The
    # trigger it replays derives the same key from the stored intent.
    reconnected = world.new_gateway()
    replay = await reconnected.handle(trigger_child(issued.snapshot), confirm=True)

    assert replay.status == "accepted" and replay.replayed is True
    assert replay.broker_order_id == first.broker_order_id
    assert len(_places(world)) == 1


@pytest.mark.asyncio
async def test_an_interrupted_send_is_never_resent_on_replay(world: World) -> None:
    issued = await world.issue()
    child = trigger_child(issued.snapshot)
    world.store.finish_error = RuntimeError("process died before the outcome")
    first = await world.gateway.handle(child, confirm=True)
    assert first.status == "sending" and first.outcome_not_recorded is True

    world.store.finish_error = None
    replay = await world.new_gateway().handle(child, confirm=True)
    assert replay.status == "sending" and replay.replayed is True
    assert len(_places(world)) == 1


@pytest.mark.asyncio
async def test_a_trigger_re_detected_under_another_key_cannot_send_again(
    world: World,
) -> None:
    issued = await world.issue()
    child = trigger_child(issued.snapshot)
    assert (await world.gateway.handle(child, confirm=True)).status == "accepted"

    for index, quantity in enumerate((child.quantity, 1), start=1):
        stray = SubmitChild(
            action="submit",
            intent_id=issued.intent_id,
            idempotency_key=f"{submit_key(issued.intent_id)}-event-{index}",
            quantity=quantity,
            limit_price_krw=child.limit_price_krw,
        )
        outcome = await world.gateway.handle(stray, confirm=True)
        assert (outcome.status, outcome.reason) == ("refused", "quantity_cap_exceeded")
    assert len(_places(world)) == 1


# --- a superseded version ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_superseded_version_issues_nothing_and_sends_nothing(
    world: World,
) -> None:
    world.table.add(plan_id=90002)  # version 4 of the same symbol
    with pytest.raises(LevelPlanRefused) as refused:
        await world.issue(plan_id=90001)
    assert refused.value.code == "plan_version_stale"
    assert world.writer.stored == []
    assert world.store.intents == {}
    assert world.spy.sends == []


@pytest.mark.asyncio
async def test_an_intent_issued_before_a_newer_version_cannot_send(
    world: World,
) -> None:
    issued = await world.issue(plan_id=90001)
    child = trigger_child(issued.snapshot)

    world.table.add(plan_id=90002)  # the producer stored the next version
    outcome = await world.gateway.handle(child, confirm=True)

    assert (outcome.status, outcome.reason) == ("refused", "plan_version_stale")
    assert world.spy.sends == []
    replay = await world.new_gateway().handle(child, confirm=True)
    assert replay.status == "refused" and replay.replayed is True
    assert world.spy.sends == []


@pytest.mark.asyncio
async def test_a_version_stored_between_reservation_and_send_is_not_sent(
    world: World,
) -> None:
    issued = await world.issue(plan_id=90001)

    async def newer_version() -> None:
        world.guard.before_pre_send = None
        world.table.add(plan_id=90002)

    world.guard.before_pre_send = newer_version
    outcome = await world.gateway.handle(trigger_child(issued.snapshot), confirm=True)

    assert (outcome.status, outcome.reason) == ("refused", "plan_version_stale")
    [child] = world.store.children
    assert (child.state.value, child.refusal_reason) == (
        "not_sent",
        "plan_version_stale",
    )
    assert world.spy.sends == []


@pytest.mark.asyncio
async def test_the_next_version_issues_after_a_submit_the_pre_send_guard_never_sent(
    world: World,
) -> None:
    """mergewake #2885: a submit proven never sent is not an order.

    The version-4 plan arrives between reservation and send, so the pre-send guard
    ends the submit ``not_sent``. The gateway's own rule ignores a never-sent child;
    the issuer must too, or every later version of the symbol is refused for good.
    """
    old = await world.issue(plan_id=90001)

    async def newer_version() -> None:
        world.guard.before_pre_send = None
        world.table.add(plan_id=90002)

    world.guard.before_pre_send = newer_version
    refused = await world.gateway.handle(trigger_child(old.snapshot), confirm=True)
    assert refused.reason == "plan_version_stale"
    [stale_child] = world.store.children
    assert stale_child.state.value == "not_sent"

    new = await world.issue(plan_id=90002)  # must not raise prior_order_status_unknown
    assert new.created is True and new.intent_id != old.intent_id
    sent = await world.gateway.handle(trigger_child(new.snapshot), confirm=True)
    assert sent.status == "accepted"
    assert len(_places(world)) == 1 and _cancels(world) == []


@pytest.mark.asyncio
async def test_the_next_version_issues_and_sends_once_after_a_stale_one(
    world: World,
) -> None:
    old = await world.issue(plan_id=90001)
    world.table.add(plan_id=90002)
    stale = await world.gateway.handle(trigger_child(old.snapshot), confirm=True)
    assert stale.reason == "plan_version_stale"

    new = await world.issue(plan_id=90002)
    assert new.created is True and new.intent_id != old.intent_id
    sent = await world.gateway.handle(trigger_child(new.snapshot), confirm=True)
    again = await world.gateway.handle(trigger_child(new.snapshot), confirm=True)
    assert sent.status == "accepted" and again.replayed is True
    assert len(_places(world)) == 1


# --- an existing order is read before it is cancelled ---------------------------------


@pytest.mark.asyncio
async def test_a_working_order_is_status_read_then_cancelled_then_replaced(
    world: World,
) -> None:
    old = await world.issue(plan_id=90001)
    old_child = trigger_child(old.snapshot)
    placed = await world.gateway.handle(old_child, confirm=True)
    assert placed.status == "accepted" and placed.broker_order_id is not None
    order_no = placed.broker_order_id
    root = old_child.idempotency_key
    world.evidence.working(root, order_no)

    world.table.add(plan_id=90002)  # the next version
    world.events.clear()
    with pytest.raises(LevelPlanRefused) as refused:
        await world.issue(plan_id=90002)

    # 1. The status is read from the journal and the ledger ...
    assert refused.value.code == "prior_order_working"
    key = cancel_key(old.intent_id, root)
    assert world.events.index(f"read:{old.intent_id}") < world.events.index(
        f"journal:sending:{key}"
    )
    # 2. ... only then is the one order cancelled, once, and nothing is issued.
    assert _cancels(world) == [f"cancel:{order_no}"]
    assert list(world.store.intents) == [old.intent_id]

    # 3. A journal "cancel accepted" does not settle the order: the ledger does.
    with pytest.raises(LevelPlanRefused) as waiting:
        await world.issue(plan_id=90002)
    assert waiting.value.code == "prior_intent_unsettled"
    assert _cancels(world) == [f"cancel:{order_no}"]

    # 4. The same cancel sent again is replayed, never re-sent.
    replay = await world.gateway.handle(
        CancelChild(
            action="cancel",
            intent_id=old.intent_id,
            idempotency_key=key,
            target_idempotency_key=root,
        ),
        confirm=True,
    )
    assert replay.replayed is True
    assert _cancels(world) == [f"cancel:{order_no}"]

    # 5. Once the broker-confirmed cancel is reconciled, the next version issues.
    world.settle(root, order_no)
    new = await world.issue(plan_id=90002)
    assert new.created is True and new.prior_filled_quantity == 0
    sent = await world.gateway.handle(trigger_child(new.snapshot), confirm=True)
    assert sent.status == "accepted"
    assert len(_places(world)) == 2 and len(_cancels(world)) == 1


@pytest.mark.asyncio
async def test_an_order_the_ledger_has_not_recorded_is_never_cancelled(
    world: World,
) -> None:
    """The forwarder refuses a cancel with no ledger row, and the gateway would
    journal that refusal as uncertain under the deterministic key for good. The
    issuer therefore sends nothing, and no cancel child is ever journaled."""
    old = await world.issue(plan_id=90001)
    root = trigger_child(old.snapshot).idempotency_key
    placed = await world.gateway.handle(trigger_child(old.snapshot), confirm=True)
    assert placed.status == "accepted"  # journal accepted; no ledger evidence yet
    order_no = placed.broker_order_id or ""
    world.table.add(plan_id=90002)

    with pytest.raises(LevelPlanRefused) as refused:
        await world.issue(plan_id=90002)
    assert refused.value.code == "prior_order_status_unknown"
    assert [item["reason"] for item in refused.value.detail["blocked"]] == [
        "ledger_row_missing"
    ]
    assert _cancels(world) == []
    assert [c.action for c in world.store.children] == ["submit"]

    # Once the ledger records the order, the same issue cancels it, once.
    world.evidence.working(root, order_no)
    with pytest.raises(LevelPlanRefused) as working:
        await world.issue(plan_id=90002)
    assert working.value.code == "prior_order_working"
    assert [c.action for c in world.store.children] == ["submit", "cancel"]
    assert _cancels(world) == [f"cancel:{order_no}"]


@pytest.mark.asyncio
async def test_a_partial_fill_before_the_cancel_shrinks_the_replacement(
    world: World,
) -> None:
    old = await world.issue(plan_id=90001)
    old_child = trigger_child(old.snapshot)
    placed = await world.gateway.handle(old_child, confirm=True)
    order_no = placed.broker_order_id or ""
    root = old_child.idempotency_key
    world.table.add(plan_id=90002)
    world.settle(root, order_no, filled=60)

    new = await world.issue(plan_id=90002)
    assert new.prior_filled_quantity == 60
    assert new.intent is not None and new.intent.max_quantity == 90
    assert _cancels(world) == []  # nothing working: nothing to cancel


@pytest.mark.asyncio
async def test_a_send_whose_outcome_is_unknown_is_not_cancelled_or_replaced(
    world: World,
) -> None:
    old = await world.issue(plan_id=90001)
    world.store.finish_error = RuntimeError("process died before the outcome")
    sent = await world.gateway.handle(trigger_child(old.snapshot), confirm=True)
    world.store.finish_error = None
    assert sent.status == "sending" and sent.outcome_not_recorded is True
    world.table.add(plan_id=90002)  # no ledger row, and the journal row is sending

    with pytest.raises(LevelPlanRefused) as refused:
        await world.issue(plan_id=90002)
    assert refused.value.code == "prior_order_status_unknown"
    assert _cancels(world) == []
    assert list(world.store.intents) == [old.intent_id]

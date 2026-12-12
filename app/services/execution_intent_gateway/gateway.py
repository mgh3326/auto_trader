"""ROB-1440 — accept one child request against a stored intent and forward it.

The order of work is the contract:

1. Env gate and per-call confirm, before any DB access.
2. Kill state read (submit and amend only).
3. Reserve: under the intent row lock, replay a known key or decide, then commit
   the journal row. Nothing reaches a broker before that commit.
4. Forward through the existing broker service, once.
5. Record the outcome.

A process that dies after step 3 leaves the row ``sending``. A retry of that key
replays ``sending`` and never sends again. Only ledger evidence can tell what
happened, and the gateway does not read it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from uuid import UUID

from app.monitoring.execution_metrics import (
    account_kind_for_mode,
    execution_stage,
    record_execution_stage,
)
from app.schemas.execution_intent import (
    BINANCE_DEMO_ACCOUNT,
    UPBIT_LIVE_ACCOUNT,
    AmendChild,
    AnyChild,
    BinanceDemoSubmitChild,
    CancelChild,
    KisUsDaySubmitChild,
    SubmitChild,
    UpbitSubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import (
    MOCK_ACCOUNTS,
    Child,
    ChildSnapshot,
    ChildState,
    Decision,
    IntentSnapshot,
    Refusal,
    decide,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.live_authority import (
    KIS_LIVE_NXT_NOT_SENT_REASONS,
    LIVE_NOT_SENT_REASONS,
    kis_live_enabled,
    toss_live_us_enabled,
)
from app.services.execution_intent_gateway.store import GatewayStore
from app.services.kis_mock_runner.control import (
    KillMode,
    KillSwitchStore,
    read_effective_kill_switch,
)

if TYPE_CHECKING:
    from app.services.execution_intent_gateway.binance_demo_gateway import (
        BinanceDemoGatewayPath,
    )
    from app.services.execution_intent_gateway.kis_us_day_shadow import (
        KisUsDayShadowPath,
    )
    from app.services.execution_intent_gateway.plan_binding import PlanGuard
    from app.services.execution_intent_gateway.upbit_gateway import UpbitGatewayPath

logger = logging.getLogger(__name__)

#: hk 8463: the real-money accounts the gateway forwards a level plan v3 intent for.
LIVE_FORWARDER_ACCOUNTS: Final = frozenset({"kis_live", "toss_live"})
#: Each live account's own gate reason; it never proves the other account unsent
#: (the hk 8354 child guard keeps the two lists apart).
_OTHER_LIVE_GATE_REASON: Final = {
    "kis_live": "toss_live_us_disabled",
    "toss_live": "kis_live_disabled",
}


def _live_gate_open(account: str, environment: Mapping[str, str]) -> bool:
    if account == "kis_live":
        return kis_live_enabled(environment)
    if account == "toss_live":
        return toss_live_us_enabled(environment)
    return False


def _live_gate_refusal(account: str) -> Refusal:
    return (
        Refusal.TOSS_LIVE_US_DISABLED
        if account == "toss_live"
        else Refusal.KIS_LIVE_DISABLED
    )


def _metric_labels(account: str) -> tuple[Any, Any]:
    if account == UPBIT_LIVE_ACCOUNT:
        return "upbit", "crypto"
    if account == "toss_live":
        return "toss", "us"
    if account == "alpaca_paper":
        return "alpaca", "us"
    return "kis", "kr"


GATEWAY_ENABLED_ENV: Final = "EXECUTION_INTENT_GATEWAY_ENABLED"
_MAX_RESULT_BYTES: Final = 16_384
_LIVE_PLAN_GUARD_CLOSE_TIMEOUT_SECONDS = 2.0
_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS = 5.0
_LIVE_OWNER_OBSERVE_SECONDS = 80.0
_LIVE_CANCEL_OBSERVE_SECONDS = 15.0
_LIVE_POST_ACK_WAIT_SECONDS = 5.0

#: ``shadowed`` (hk 5441): a shadow intent's child passed every check and nothing
#: was sent. A child proven not sent is answered as ``refused`` with its reason.
OutcomeStatus = Literal[
    "accepted", "uncertain", "sending", "refused", "conflict", "shadowed"
]

__all__ = ["ForwardResult", "GatewayOutcome", "IntentGateway"]


class BrokerForwarder(Protocol):
    async def submit(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ForwardResult: ...

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult: ...

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult: ...


@dataclass(frozen=True, slots=True)
class GatewayOutcome:
    status: OutcomeStatus
    reason: str | None = None
    child_id: int | None = None
    broker_order_id: str | None = None
    result: dict[str, Any] | None = None
    replayed: bool = False
    outcome_not_recorded: bool = False


def _refused(reason: Refusal, child_id: int | None = None) -> GatewayOutcome:
    return GatewayOutcome(status="refused", reason=reason.value, child_id=child_id)


def _replay(child: ChildSnapshot) -> GatewayOutcome:
    return GatewayOutcome(
        # Proven not sent replays as the refusal it is (design B29).
        status="refused" if child.state is ChildState.NOT_SENT else child.state.value,
        reason=child.refusal_reason,
        child_id=child.child_id,
        broker_order_id=child.broker_order_id,
        result=child.result,
        replayed=True,
    )


def _bounded_result(raw: dict[str, Any]) -> dict[str, Any]:
    """A JSON-safe copy small enough to journal and replay."""
    try:
        encoded = json.dumps(raw, default=str, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return {"unserializable": True, "success": raw.get("success") is True}
    if len(encoded.encode("utf-8")) > _MAX_RESULT_BYTES:
        return {"truncated": True, "success": raw.get("success") is True}
    return json.loads(encoded)


class IntentGateway:
    def __init__(
        self,
        *,
        store: GatewayStore,
        forwarders: Mapping[str, BrokerForwarder],
        kill_switch: KillSwitchStore,
        environment: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        upbit: UpbitGatewayPath | None = None,
        plan_guard: PlanGuard | None = None,
        kis_us_day_shadow: KisUsDayShadowPath | None = None,
        live_kill_switch: KillSwitchStore | None = None,
        toss_live_kill_switch: KillSwitchStore | None = None,
        binance_demo: BinanceDemoGatewayPath | None = None,
    ) -> None:
        not_mock = set(forwarders) - MOCK_ACCOUNTS - LIVE_FORWARDER_ACCOUNTS
        if not_mock:
            raise ValueError(f"forwarders for unsupported accounts: {sorted(not_mock)}")
        # hk 5441: the upbit_live account has its own path (mandate, sleeve,
        # account kill row, shadow or live forwarder). It is not a "forwarder"
        # of this class and cannot be passed as one.
        self._upbit = upbit
        # hk 8793: the Binance Spot Demo account (mock) has its own path as well.
        self._binance_demo = binance_demo
        self._kis_us_day_shadow = kis_us_day_shadow
        # hk 6991: the pre-send re-read of a v3 intent's plan row (design 6939
        # §5.1). Without it a v3 submit/amend is never forwarded.
        self._plan_guard = plan_guard
        self._store = store
        self._forwarders = dict(forwarders)
        self._kill_switch = kill_switch
        self._live_kill_switch = live_kill_switch
        # hk 8463: the Toss live US account's own kill row (``toss_live_us``).
        self._toss_live_kill_switch = toss_live_kill_switch
        self._environment = os.environ if environment is None else environment
        self._clock = clock

    async def refuse_misshaped_upbit_child(
        self, intent_id: UUID, *, idempotency_key: str, confirm: bool
    ) -> GatewayOutcome | None:
        """Design 5438 §3.3: a submit of the wrong field set for an ``upbit_live``
        intent is ``refused/child_shape_invalid_for_account`` with no journal row.

        The transport calls this for a submit it could not validate. ``None``
        means the request is simply invalid, as before: the gateway is off or
        unconfirmed (nothing is read then), or the intent is not an upbit one.
        """
        if self._environment.get(GATEWAY_ENABLED_ENV) != "true" or confirm is not True:
            return None
        if self._upbit is None:
            return None
        if await self._upbit.account_of(intent_id) != UPBIT_LIVE_ACCOUNT:
            return None
        # The lookup waits for the key's lock, which every reservation holds
        # until it commits, so it cannot read past a row that is inserted and
        # not committed yet. If it cannot get the lock or cannot read, it
        # raises and the transport answers 503: unknown, not a refusal.
        if await self._upbit.key_is_journaled(idempotency_key):
            # The key already names a child, perhaps a working order. A changed
            # body under it is a conflict, exactly as in ``handle``: a refusal
            # would tell the executor nothing was sent under this key.
            return GatewayOutcome(status="conflict", reason="idempotency_key_reused")
        return _refused(Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT)

    async def handle(
        self, request: AnyChild, *, confirm: bool = False
    ) -> GatewayOutcome:
        if self._environment.get(GATEWAY_ENABLED_ENV) != "true":
            return _refused(Refusal.GATEWAY_DISABLED)
        if confirm is not True:
            return _refused(Refusal.CONFIRM_REQUIRED)

        if isinstance(request, KisUsDaySubmitChild):
            if self._kis_us_day_shadow is None:
                return _refused(Refusal.FORWARDER_UNAVAILABLE)
            return await self._kis_us_day_shadow.handle(request)

        if self._binance_demo is not None:
            demo_account = await self._binance_demo.account_of(request.intent_id)
            if demo_account == BINANCE_DEMO_ACCOUNT:
                return await self._binance_demo.handle(request)
        if isinstance(request, BinanceDemoSubmitChild):
            # Only a ``binance_spot_demo`` intent takes this shape; nothing was decided.
            return _refused(Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT)
        if self._upbit is not None:
            account = await self._upbit.account_of(request.intent_id)
            if account == UPBIT_LIVE_ACCOUNT:
                return await self._upbit.handle(request)
            if isinstance(request, UpbitSubmitChild):
                return _refused(
                    Refusal.INTENT_NOT_FOUND
                    if account is None
                    else Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT
                )
        if isinstance(request, UpbitSubmitChild):
            # Only an upbit_live intent takes this shape; nothing was decided.
            return _refused(Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT)

        live_account: str | None = None
        refuse_new: Refusal | None = None
        if LIVE_FORWARDER_ACCOUNTS & set(self._forwarders):
            journal = await self._store.read_intent_journal(request.intent_id)
            account = journal.intent.account if journal is not None else None
            if account in LIVE_FORWARDER_ACCOUNTS and account in self._forwarders:
                live_account = account
        live_kis = live_account == "kis_live"
        live_toss = live_account == "toss_live"
        live_kill = (
            self._live_kill_switch
            if live_kis
            else self._toss_live_kill_switch
            if live_toss
            else None
        )
        if live_account is not None:
            if not _live_gate_open(live_account, self._environment):
                refuse_new = _live_gate_refusal(live_account)
            elif request.action != "cancel" and live_kill is None:
                refuse_new = Refusal.SUBMISSIONS_KILLED

        kill_mode: KillMode | None = None
        if request.action != "cancel" and refuse_new is None:
            kill_switch = live_kill if live_account is not None else self._kill_switch
            assert kill_switch is not None
            kill_mode = (await read_effective_kill_switch(kill_switch)).mode

        def decide_child(
            intent: IntentSnapshot, children: Sequence[ChildSnapshot]
        ) -> Decision:
            if live_account is not None and not _live_gate_open(
                live_account, self._environment
            ):
                return Decision(refusal=_live_gate_refusal(live_account))
            return decide(
                request,
                intent=intent,
                children=children,
                # Read under the intent row lock: a wait for that lock must not
                # let an expired authorization pass on a stale time.
                now=self._clock(),
                kill_mode=kill_mode,
                forwarder_accounts=frozenset(self._forwarders),
                allow_live_kis=live_kis,
                allow_live_toss=live_toss,
            )

        detect_started_at = time.perf_counter()
        now = self._clock()
        reservation_options = (
            {"refuse_new": refuse_new} if refuse_new is not None else {}
        )
        reservation = await self._store.reserve(
            request,
            request_digest=contract_digest(request),
            now=now,
            decide=decide_child,
            **reservation_options,
        )
        intent = reservation.intent
        if intent is not None:
            venue, market = _metric_labels(intent.account)
            account_kind = account_kind_for_mode(
                intent.account, shadow=intent.execution_mode == "shadow"
            )
            record_execution_stage(
                venue=venue,
                market=market,
                account_kind=account_kind,
                stage="detect",
                outcome="success" if reservation.decision is not None else "blocked",
                duration_seconds=time.perf_counter() - detect_started_at,
            )
            if reservation.decision is not None:
                record_execution_stage(
                    venue=venue,
                    market=market,
                    account_kind=account_kind,
                    stage="gate",
                    outcome=(
                        "blocked"
                        if reservation.decision.refusal is not None
                        else "success"
                    ),
                    duration_seconds=0.0,
                )

        if reservation.refusal_without_row is not None:
            return _refused(reservation.refusal_without_row)
        if reservation.conflict:
            return GatewayOutcome(status="conflict", reason="idempotency_key_reused")
        child = reservation.child
        if child is None:
            raise RuntimeError("gateway store returned no child row")
        if not reservation.is_new:
            return _replay(child)
        decision = reservation.decision
        if decision is None or reservation.intent is None:
            raise RuntimeError("gateway store returned an incomplete reservation")
        if decision.refusal is not None:
            return _refused(decision.refusal, child.child_id)

        if reservation.intent.schema_version == 3 and request.action != "cancel":
            return await self._forward_plan_bound(
                request, reservation.intent, child, decision
            )
        if reservation.intent.account == "kis_live" and isinstance(
            request, CancelChild
        ):
            return await self._observe_live_cancel(
                request, reservation.intent, child, decision
            )
        return await self._forward_and_record(
            request, reservation.intent, child, decision
        )

    async def _forward_plan_bound(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        """Hold the v3 plan guard through the first send or a proven refusal."""
        if self._plan_guard is None:
            logger.error(
                "intent gateway v3 child has no plan guard: child_id=%s", child.child_id
            )
            return GatewayOutcome(
                status="sending", child_id=child.child_id, outcome_not_recorded=True
            )
        if intent.account == "kis_live" and request.action == "submit":
            return await self._observe_live_submit(request, intent, child, decision)
        if intent.account == "toss_live":
            # hk 8463: a real-money send is not abandoned when its caller goes
            # away: the guarded send and its journal write finish on their own.
            from app.services.brokers.kis.live_tasks import track_live_task

            return await asyncio.shield(
                track_live_task(self._guarded_forward(request, intent, child, decision))
            )
        return await self._guarded_forward(request, intent, child, decision)

    async def _guarded_forward(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        assert self._plan_guard is not None
        try:
            hook = self._plan_guard.pre_send(intent, request.action)
            refusal = await hook.__aenter__()
        except Exception as exc:  # noqa: BLE001 - nothing was sent
            logger.error(
                "intent gateway pre-send hook failed: child_id=%s error_class=%s",
                child.child_id,
                type(exc).__name__,
            )
            return GatewayOutcome(
                status="sending", child_id=child.child_id, outcome_not_recorded=True
            )
        try:
            if refusal is not None:
                try:
                    recorded = await self._store.finish(
                        child.child_id,
                        state=ChildState.NOT_SENT,
                        broker_order_id=None,
                        result={"not_sent_reason": refusal.value},
                        now=self._clock(),
                        refusal_reason=refusal.value,
                    )
                except Exception as exc:  # noqa: BLE001 - stays sending, not resent
                    logger.error(
                        "intent gateway not_sent not recorded: child_id=%s error_class=%s",
                        child.child_id,
                        type(exc).__name__,
                    )
                    recorded = False
                if not recorded:
                    return GatewayOutcome(
                        status="sending",
                        child_id=child.child_id,
                        outcome_not_recorded=True,
                    )
                return _refused(refusal, child.child_id)
            if intent.account == "alpaca_paper" and request.action == "submit":
                current = await self._store.read_intent_journal(intent.intent_id)
                if current is None:
                    return _refused(Refusal.INTENT_NOT_FOUND)
                reserved = next(
                    (row for row in current.children if row.child_id == child.child_id),
                    None,
                )
                if reserved is None:
                    return _refused(Refusal.INTENT_NOT_FOUND)
                if reserved.state is not ChildState.SENDING:
                    return _replay(reserved)
            return await self._forward_and_record(request, intent, child, decision)
        finally:
            await hook.__aexit__(None, None, None)

    async def _observe_live_submit(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        """Observe one owner without cancelling an already dispatched send."""
        from app.services.brokers.kis.domestic_attempt import DomesticSendAttempt
        from app.services.brokers.kis.live_tasks import track_live_task

        attempt = DomesticSendAttempt(ack_commit_required=True)
        stop = asyncio.Event()

        def stop_unsent() -> None:
            attempt.revoke()
            stop.set()

        owner = track_live_task(
            self._own_live_submit(request, intent, child, decision, attempt, stop),
            before_shutdown=stop_unsent,
        )
        try:
            done, _ = await asyncio.wait({owner}, timeout=_LIVE_OWNER_OBSERVE_SECONDS)
        except asyncio.CancelledError:
            stop.set()
            attempt.revoke()
            deadline = asyncio.get_running_loop().time() + _LIVE_CANCEL_OBSERVE_SECONDS
            while not owner.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait({owner}, timeout=remaining)
                except asyncio.CancelledError:
                    continue
            raise
        if done:
            return owner.result()
        stop.set()
        attempt.revoke()
        ack = attempt.acknowledgment
        return GatewayOutcome(
            status="sending",
            child_id=child.child_id,
            broker_order_id=ack.order_id if ack is not None else None,
            outcome_not_recorded=True,
        )

    async def _own_live_submit(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
        attempt: Any,
        stop: asyncio.Event,
    ) -> GatewayOutcome:
        """The sole E1 writer for one live submit, including after caller cancellation."""
        from app.services.brokers.kis.domestic_attempt import domestic_attempt
        from app.services.brokers.kis.live_tasks import (
            settle_within,
            track_live_task,
        )
        from app.services.brokers.kis.order_id import normalize_broker_order_id
        from app.services.execution_intent_gateway.plan_binding import (
            LIVE_PLAN_GUARD_BUDGET_SECONDS,
        )

        assert self._plan_guard is not None
        work: asyncio.Future[ForwardResult] | None = None
        guard_enter: asyncio.Future[Refusal | None] | None = None
        hook: Any = None
        guard_open = False
        guard_closing = False
        ack_wait: asyncio.Task[bool] | None = None
        stop_wait: asyncio.Task[bool] | None = None

        async def close_guard() -> None:
            nonlocal guard_open, guard_closing
            if not guard_open:
                return
            guard_open = False
            guard_closing = True
            try:
                await settle_within(
                    hook.__aexit__(None, None, None),
                    seconds=_LIVE_PLAN_GUARD_CLOSE_TIMEOUT_SECONDS,
                    grace=0.1,
                )
            except Exception as exc:  # noqa: BLE001 - retain the broker outcome
                logger.error(
                    "kis live plan guard close failed: error_class=%s",
                    type(exc).__name__,
                )
            finally:
                guard_closing = False

        def cancel_guard_entry() -> None:
            if (
                guard_enter is not None
                and not guard_enter.done()
                and not guard_closing
                and (
                    not isinstance(guard_enter, asyncio.Task)
                    or not guard_enter.cancelling()
                )
            ):
                guard_enter.cancel()

        async def persist_not_sent(
            reason: Refusal, *, error_class: str | None = None
        ) -> GatewayOutcome:
            result: dict[str, Any] = {"not_sent_reason": reason.value}
            if error_class is not None:
                result["pre_send_error_class"] = error_class
            return await self._persist_live_outcome(
                request,
                intent,
                child,
                state=ChildState.NOT_SENT,
                broker_order_id=None,
                result=result,
                refusal_reason=reason.value,
            )

        with domestic_attempt(attempt):
            deadline = (
                asyncio.get_running_loop().time() + LIVE_PLAN_GUARD_BUDGET_SECONDS
            )
            attempt.plan_deadline = deadline

            try:
                if stop.is_set():
                    attempt.revoke()
                    return await persist_not_sent(Refusal.LOWER_GUARD_REFUSED)

                try:
                    hook = self._plan_guard.pre_send(intent, request.action)
                except Exception as exc:  # noqa: BLE001 - no work exists yet
                    return await persist_not_sent(
                        Refusal.STRATEGY_UNAVAILABLE, error_class=type(exc).__name__
                    )
                stop_wait = asyncio.create_task(stop.wait())

                async def enter_guard() -> Refusal | None:
                    nonlocal guard_open
                    refusal = await hook.__aenter__()
                    guard_open = True
                    # A cancellation-resistant __aenter__ can return after the
                    # owner has already recorded proven-unsent shutdown.
                    if attempt.revoked:
                        await close_guard()
                    return refusal

                guard_enter = track_live_task(enter_guard())
                try:
                    done, _ = await asyncio.wait(
                        {guard_enter, stop_wait},
                        timeout=max(0, deadline - asyncio.get_running_loop().time()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if stop.is_set() and attempt.revoke():
                        cancel_guard_entry()
                        await close_guard()
                        return await persist_not_sent(Refusal.LOWER_GUARD_REFUSED)
                    if not done:
                        attempt.revoke()
                        cancel_guard_entry()
                        await close_guard()
                        return await persist_not_sent(
                            Refusal.STRATEGY_UNAVAILABLE, error_class="TimeoutError"
                        )
                    refusal = guard_enter.result()
                except Exception as exc:  # noqa: BLE001 - no work exists yet
                    return await persist_not_sent(
                        Refusal.STRATEGY_UNAVAILABLE, error_class=type(exc).__name__
                    )
                if refusal is None and stop.is_set():
                    attempt.revoke()
                    refusal = Refusal.LOWER_GUARD_REFUSED
                if refusal is not None:
                    await close_guard()
                    return await persist_not_sent(refusal)

                work = track_live_task(
                    self._forward_live_observed(request, intent, decision)
                )
                ack_wait = asyncio.create_task(attempt.ack_ready.wait())
                stop_handled = False
                active_deadline: float | None = deadline
                forwarded: ForwardResult | None = None
                revoked = False
                while True:
                    attempt.capture_acknowledgment() if work.done() else None
                    if attempt.acknowledgment is not None:
                        break
                    if work.done():
                        if not work.cancelled():
                            forwarded = work.result()
                        break
                    if not stop_handled and stop.is_set():
                        stop_handled = True
                        if attempt.revoke():
                            revoked = True
                            work.cancel()
                            break
                    now = asyncio.get_running_loop().time()
                    if active_deadline is not None and now >= active_deadline:
                        active_deadline = None
                        if attempt.revoke():
                            revoked = True
                            work.cancel()
                            break
                        await close_guard()
                    pending: set[asyncio.Future[Any]] = {work, ack_wait}
                    if not stop_handled:
                        pending.add(stop_wait)
                    timeout = (
                        None
                        if active_deadline is None
                        else max(0, active_deadline - now)
                    )
                    await asyncio.wait(
                        pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                    )

                await close_guard()
                attempt.capture_acknowledgment()
                ack = attempt.acknowledgment
                if ack is not None:
                    outcome = await self._persist_live_outcome(
                        request,
                        intent,
                        child,
                        state=ChildState.ACCEPTED,
                        broker_order_id=ack.order_id,
                        result={
                            "success": True,
                            "requested_venue": attempt.requested_venue,
                            "krx_fwdg_ord_orgno": ack.branch_no,
                            "ledger_id": None,
                        },
                    )
                    if (
                        outcome.status == "accepted"
                        and normalize_broker_order_id(outcome.broker_order_id)
                        == ack.order_id
                        and not outcome.outcome_not_recorded
                    ):
                        attempt.ack_committed.set()
                    else:
                        logger.critical(
                            "kis live ACK journal conflict: child_id=%s order_id=%s branch=%s",
                            child.child_id,
                            ack.order_id,
                            ack.branch_no,
                        )
                        if work is not None and not work.done():
                            work.cancel()
                        return GatewayOutcome(
                            status="sending",
                            child_id=child.child_id,
                            broker_order_id=ack.order_id,
                            outcome_not_recorded=True,
                        )
                elif revoked:
                    outcome = await persist_not_sent(Refusal.LOWER_GUARD_REFUSED)
                elif (
                    forwarded is not None
                    and intent.venue == "nxt"
                    and forwarded.accepted
                    and forwarded.broker_order_id is not None
                ):
                    # hk 8288: an NXT forward is accepted only after the P2
                    # journal ACK (order and branch numbers) was written.
                    outcome = await self._persist_live_outcome(
                        request,
                        intent,
                        child,
                        state=ChildState.ACCEPTED,
                        broker_order_id=forwarded.broker_order_id,
                        result=_bounded_result(forwarded.result),
                    )
                elif forwarded is not None and (
                    forwarded.not_sent_reason in LIVE_NOT_SENT_REASONS
                    or forwarded.not_sent_reason == Refusal.PLAN_VERSION_STALE.value
                ):
                    reason = Refusal(forwarded.not_sent_reason)
                    outcome = await persist_not_sent(reason)
                elif attempt.revoke():
                    outcome = await persist_not_sent(Refusal.LOWER_GUARD_REFUSED)
                else:
                    outcome = await self._persist_live_outcome(
                        request,
                        intent,
                        child,
                        state=ChildState.UNCERTAIN,
                        broker_order_id=None,
                        result=_bounded_result(forwarded.result) if forwarded else {},
                    )
                if work is not None and not work.done():
                    await asyncio.wait({work}, timeout=_LIVE_POST_ACK_WAIT_SECONDS)
                return outcome
            except asyncio.CancelledError:
                unsent = attempt.revoke()
                if unsent:
                    cancel_guard_entry()
                    if work is not None and not work.done():
                        if not isinstance(work, asyncio.Task) or work.cancelling() == 0:
                            work.cancel()
                    await close_guard()
                    await persist_not_sent(Refusal.LOWER_GUARD_REFUSED)
                attempt.capture_acknowledgment()
                if (
                    attempt.acknowledgment is not None
                    and not attempt.ack_committed.is_set()
                ):
                    logger.critical(
                        "kis live ACK owner stopped before completion: child_id=%s order_id=%s branch=%s",
                        child.child_id,
                        attempt.acknowledgment.order_id,
                        attempt.acknowledgment.branch_no,
                    )
                raise
            finally:
                if ack_wait is not None:
                    ack_wait.cancel()
                if stop_wait is not None:
                    stop_wait.cancel()
                await close_guard()

    async def _forward_live_observed(
        self, request: Child, intent: IntentSnapshot, decision: Decision
    ) -> ForwardResult:
        try:
            with execution_stage(
                venue="kis",
                market="kr",
                account_kind=account_kind_for_mode(
                    intent.account, shadow=intent.execution_mode == "shadow"
                ),
                stage="broker_accept",
            ) as observation:
                forwarded = await self._forward(request, intent, decision)
                if not forwarded.accepted:
                    observation.mark("uncertain")
                return forwarded
        except Exception as exc:  # noqa: BLE001 - send may have crossed the wire
            logger.error("kis live forward raised: error_class=%s", type(exc).__name__)
            return ForwardResult(False, None, {"error_class": type(exc).__name__})

    async def _own_live_cancel_outcome(
        self,
        request: CancelChild,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        order_id: str,
        result: dict[str, Any],
    ) -> GatewayOutcome:
        """Persist a cancel ACK; the live ledger remains open for fill evidence."""
        try:
            return await self._persist_live_outcome(
                request,
                intent,
                child,
                state=ChildState.ACCEPTED,
                broker_order_id=order_id,
                result=result,
            )
        except asyncio.CancelledError:
            logger.critical(
                "kis live cancel ACK owner stopped: child_id=%s order_id=%s",
                child.child_id,
                order_id,
            )
            raise

    async def _observe_live_cancel(
        self,
        request: CancelChild,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        from app.services.brokers.kis.domestic_attempt import (
            DomesticSendAttempt,
            domestic_attempt,
        )
        from app.services.brokers.kis.live_tasks import track_live_task

        attempt = DomesticSendAttempt(e1_live_cancel=True)
        stop = asyncio.Event()

        async def own() -> GatewayOutcome:
            with domestic_attempt(attempt):
                work = track_live_task(
                    self._forward_live_observed(request, intent, decision)
                )
                stop_wait = asyncio.create_task(stop.wait())

                async def persist_not_sent() -> GatewayOutcome:
                    return await self._persist_live_outcome(
                        request,
                        intent,
                        child,
                        state=ChildState.NOT_SENT,
                        broker_order_id=None,
                        result={"not_sent_reason": Refusal.LOWER_GUARD_REFUSED.value},
                        refusal_reason=Refusal.LOWER_GUARD_REFUSED.value,
                    )

                def cancel_work() -> None:
                    if not work.done() and (
                        not isinstance(work, asyncio.Task) or work.cancelling() == 0
                    ):
                        work.cancel()

                try:
                    await asyncio.wait(
                        {work, stop_wait}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if attempt.revoked:
                        cancel_work()
                        return await persist_not_sent()
                    forwarded = await work
                    return await self._record_forwarded(
                        request, intent, child, decision, forwarded
                    )
                except asyncio.CancelledError:
                    if attempt.revoke():
                        cancel_work()
                        await persist_not_sent()
                    raise
                finally:
                    stop_wait.cancel()

        def stop_unsent() -> None:
            if attempt.revoke():
                stop.set()

        owner = track_live_task(own(), before_shutdown=stop_unsent)
        try:
            done, _ = await asyncio.wait({owner}, timeout=_LIVE_CANCEL_OBSERVE_SECONDS)
        except asyncio.CancelledError:
            if attempt.revoke():
                stop.set()
            deadline = asyncio.get_running_loop().time() + _LIVE_CANCEL_OBSERVE_SECONDS
            while not owner.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait({owner}, timeout=remaining)
                except asyncio.CancelledError:
                    continue
            raise
        if done:
            return owner.result()
        if attempt.revoke():
            stop.set()
        return GatewayOutcome(
            status="sending",
            child_id=child.child_id,
            broker_order_id=decision.target_broker_order_id,
            outcome_not_recorded=True,
        )

    async def _persist_live_outcome(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        refusal_reason: str | None = None,
    ) -> GatewayOutcome:
        """Persist once, without accumulating stuck journal calls on retries."""
        from app.services.brokers.kis.live_tasks import track_live_task
        from app.services.brokers.kis.order_id import normalize_broker_order_id

        delay = 0.05
        write: asyncio.Future[bool] | None = None
        read: asyncio.Future[Any] | None = None
        write_cancelled = read_cancelled = False
        try:
            while True:
                if write is None:
                    write = track_live_task(
                        self._store.finish(
                            child.child_id,
                            state=state,
                            broker_order_id=broker_order_id,
                            result=result,
                            now=self._clock(),
                            refusal_reason=refusal_reason,
                        )
                    )
                    write_cancelled = False
                done, _ = await asyncio.wait(
                    {write}, timeout=_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS
                )
                if done:
                    completed, write = write, None
                    if not completed.cancelled():
                        try:
                            if completed.result():
                                return GatewayOutcome(
                                    status="refused"
                                    if state is ChildState.NOT_SENT
                                    else state.value,
                                    reason=refusal_reason,
                                    child_id=child.child_id,
                                    broker_order_id=broker_order_id,
                                    result=result,
                                )
                        except Exception as exc:  # noqa: BLE001 - commit may have succeeded
                            logger.error(
                                "kis live outcome write failed: error_class=%s",
                                type(exc).__name__,
                            )
                elif not write_cancelled:
                    write.cancel()
                    write_cancelled = True

                if read is None:
                    read = track_live_task(
                        self._store.read_child(request.idempotency_key)
                    )
                    read_cancelled = False
                done, _ = await asyncio.wait(
                    {read}, timeout=_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS
                )
                if done:
                    completed, read = read, None
                    found = None
                    if not completed.cancelled():
                        try:
                            found = completed.result()
                        except Exception as exc:  # noqa: BLE001 - retry the read
                            logger.error(
                                "kis live outcome read failed: error_class=%s",
                                type(exc).__name__,
                            )
                    if found is not None:
                        found_intent, stored = found
                        same_identity = (
                            found_intent == intent.intent_id
                            and stored.child_id == child.child_id
                            and stored.request_digest == child.request_digest
                        )
                        if not same_identity:
                            logger.error(
                                "kis live child_outcome_conflict: child_id=%s",
                                child.child_id,
                            )
                            return GatewayOutcome(
                                status="sending",
                                child_id=child.child_id,
                                outcome_not_recorded=True,
                            )
                        if stored.state is not ChildState.SENDING:
                            matches = (
                                stored.state is state
                                and normalize_broker_order_id(stored.broker_order_id)
                                == normalize_broker_order_id(broker_order_id)
                                and stored.refusal_reason == refusal_reason
                            )
                            if not matches:
                                logger.error(
                                    "kis live child_outcome_conflict: child_id=%s",
                                    child.child_id,
                                )
                            return GatewayOutcome(
                                status="refused"
                                if stored.state is ChildState.NOT_SENT
                                else stored.state.value,
                                reason=stored.refusal_reason,
                                child_id=stored.child_id,
                                broker_order_id=stored.broker_order_id,
                                result=stored.result,
                            )
                elif not read_cancelled:
                    read.cancel()
                    read_cancelled = True
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
        finally:
            if write is not None and not write.done() and not write_cancelled:
                write.cancel()
            if read is not None and not read.done() and not read_cancelled:
                read.cancel()

    async def _forward_and_record(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        venue, market = _metric_labels(intent.account)
        account_kind = account_kind_for_mode(
            intent.account, shadow=intent.execution_mode == "shadow"
        )
        try:
            with execution_stage(
                venue=venue,
                market=market,
                account_kind=account_kind,
                stage="broker_accept",
            ) as broker_observation:
                forwarded = await self._forward(request, intent, decision)
                if not forwarded.accepted:
                    broker_observation.mark("uncertain")
        except Exception as exc:  # noqa: BLE001 - the send may have crossed the wire
            logger.error(
                "intent gateway forward raised: child_id=%s error_class=%s",
                child.child_id,
                type(exc).__name__,
            )
            forwarded = ForwardResult(
                accepted=False,
                broker_order_id=None,
                result={"error_class": type(exc).__name__},
            )

        return await self._record_forwarded(request, intent, child, decision, forwarded)

    async def _record_forwarded(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
        forwarded: ForwardResult,
    ) -> GatewayOutcome:
        venue, market = _metric_labels(intent.account)
        account_kind = account_kind_for_mode(
            intent.account, shadow=intent.execution_mode == "shadow"
        )
        needs_order_id = request.action != "cancel"
        accepted = forwarded.accepted and (
            forwarded.broker_order_id is not None or not needs_order_id
        )
        proven_unsent = (
            intent.account == "alpaca_paper"
            and not accepted
            and forwarded.broker_order_id is None
            and forwarded.not_sent_reason == Refusal.LOWER_GUARD_REFUSED.value
        ) or (
            intent.account in LIVE_FORWARDER_ACCOUNTS
            and not accepted
            and forwarded.broker_order_id is None
            and forwarded.not_sent_reason != _OTHER_LIVE_GATE_REASON[intent.account]
            and not (
                intent.account == "toss_live"
                and forwarded.not_sent_reason in KIS_LIVE_NXT_NOT_SENT_REASONS
            )
            and (
                forwarded.not_sent_reason in LIVE_NOT_SENT_REASONS
                or (
                    intent.schema_version == 3
                    and forwarded.not_sent_reason == Refusal.PLAN_VERSION_STALE.value
                )
            )
        )
        state = (
            ChildState.NOT_SENT
            if proven_unsent
            else ChildState.ACCEPTED
            if accepted
            else ChildState.UNCERTAIN
        )
        broker_order_id = forwarded.broker_order_id
        if broker_order_id is None and intent.account == "kis_live":
            from app.services.brokers.kis.domestic_attempt import current_attempt

            attempt = current_attempt()
            if attempt is not None and attempt.acknowledgment is not None:
                broker_order_id = attempt.acknowledgment.order_id
        result = _bounded_result(forwarded.result)

        if (
            intent.account == "kis_live"
            and isinstance(request, CancelChild)
            and accepted
        ):
            order_id = decision.target_broker_order_id
            if order_id is not None:
                return await self._own_live_cancel_outcome(
                    request, intent, child, order_id, result
                )

        try:
            with execution_stage(
                venue=venue,
                market=market,
                account_kind=account_kind,
                stage="fill_reconcile",
            ) as reconcile_observation:
                reason = forwarded.not_sent_reason if proven_unsent else None
                recorded = await self._store.finish(
                    child.child_id,
                    state=state,
                    broker_order_id=broker_order_id,
                    result=result,
                    now=self._clock(),
                    **({"refusal_reason": reason} if reason is not None else {}),
                )
                if not recorded:
                    reconcile_observation.mark("uncertain")
        except Exception as exc:  # noqa: BLE001 - the row stays sending, not resent
            logger.error(
                "intent gateway outcome not recorded: child_id=%s error_class=%s",
                child.child_id,
                type(exc).__name__,
            )
            recorded = False
        if not recorded:
            return GatewayOutcome(
                status="sending",
                child_id=child.child_id,
                broker_order_id=broker_order_id,
                result=result,
                outcome_not_recorded=True,
            )
        return GatewayOutcome(
            status="refused" if state is ChildState.NOT_SENT else state.value,
            reason=forwarded.not_sent_reason if proven_unsent else None,
            child_id=child.child_id,
            broker_order_id=broker_order_id,
            result=result,
        )

    async def _forward(
        self, request: Child, intent: IntentSnapshot, decision: Decision
    ) -> ForwardResult:
        forwarder = self._forwarders[intent.account]
        if isinstance(request, SubmitChild):
            return await forwarder.submit(intent, request)
        order_id = decision.target_broker_order_id
        if order_id is None:
            raise RuntimeError("allowed amend or cancel has no target order id")
        if isinstance(request, AmendChild):
            return await forwarder.amend(intent, request, broker_order_id=order_id)
        return await forwarder.cancel(intent, request, broker_order_id=order_id)

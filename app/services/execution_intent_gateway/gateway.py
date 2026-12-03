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
    UPBIT_LIVE_ACCOUNT,
    AmendChild,
    AnyChild,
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
    LIVE_NOT_SENT_REASONS,
    kis_live_enabled,
)
from app.services.execution_intent_gateway.store import GatewayStore
from app.services.kis_mock_runner.control import (
    KillMode,
    KillSwitchStore,
    read_effective_kill_switch,
)

if TYPE_CHECKING:
    from app.services.execution_intent_gateway.kis_us_day_shadow import (
        KisUsDayShadowPath,
    )
    from app.services.execution_intent_gateway.plan_binding import PlanGuard
    from app.services.execution_intent_gateway.upbit_gateway import UpbitGatewayPath

logger = logging.getLogger(__name__)

GATEWAY_ENABLED_ENV: Final = "EXECUTION_INTENT_GATEWAY_ENABLED"
_MAX_RESULT_BYTES: Final = 16_384
_LIVE_PLAN_GUARD_CLOSE_TIMEOUT_SECONDS = 2.0
_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS = 5.0

#: ``shadowed`` (hk 5441): a shadow intent's child passed every check and nothing
#: was sent. A child proven not sent is answered as ``refused`` with its reason.
OutcomeStatus = Literal[
    "accepted", "uncertain", "sending", "refused", "conflict", "shadowed"
]

__all__ = ["ForwardResult", "GatewayOutcome", "IntentGateway"]


def _consume_guard_close(task: asyncio.Future[Any]) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001 - preserve the ACK
        logger.error(
            "kis live plan guard close failed: error_class=%s", type(exc).__name__
        )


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


class _LiveAckRecovery(Exception):
    def __init__(self, acknowledgment: Any, *, cancelled: bool) -> None:
        self.acknowledgment = acknowledgment
        self.cancelled = cancelled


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
    ) -> None:
        not_mock = set(forwarders) - MOCK_ACCOUNTS - {"kis_live"}
        if not_mock:
            raise ValueError(f"forwarders for unsupported accounts: {sorted(not_mock)}")
        # hk 5441: the upbit_live account has its own path (mandate, sleeve,
        # account kill row, shadow or live forwarder). It is not a "forwarder"
        # of this class and cannot be passed as one.
        self._upbit = upbit
        self._kis_us_day_shadow = kis_us_day_shadow
        # hk 6991: the pre-send re-read of a v3 intent's plan row (design 6939
        # §5.1). Without it a v3 submit/amend is never forwarded.
        self._plan_guard = plan_guard
        self._store = store
        self._forwarders = dict(forwarders)
        self._kill_switch = kill_switch
        self._live_kill_switch = live_kill_switch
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

        live_kis = False
        refuse_new: Refusal | None = None
        if "kis_live" in self._forwarders:
            journal = await self._store.read_intent_journal(request.intent_id)
            live_kis = journal is not None and journal.intent.account == "kis_live"
            if live_kis and not kis_live_enabled(self._environment):
                refuse_new = Refusal.KIS_LIVE_DISABLED
            elif (
                live_kis
                and request.action != "cancel"
                and self._live_kill_switch is None
            ):
                refuse_new = Refusal.SUBMISSIONS_KILLED

        kill_mode: KillMode | None = None
        if request.action != "cancel" and refuse_new is None:
            kill_switch = self._live_kill_switch if live_kis else self._kill_switch
            assert kill_switch is not None
            kill_mode = (await read_effective_kill_switch(kill_switch)).mode

        def decide_child(
            intent: IntentSnapshot, children: Sequence[ChildSnapshot]
        ) -> Decision:
            if live_kis and not kis_live_enabled(self._environment):
                return Decision(refusal=Refusal.KIS_LIVE_DISABLED)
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
            venue = "upbit" if intent.account == UPBIT_LIVE_ACCOUNT else "kis"
            market = "crypto" if venue == "upbit" else "kr"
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
        """hk 6991 pre-send hook (design 6939 §5.1).

        Takes the plan row lock, re-reads the row's latest change and the prior
        intents, and holds the lock through the forwarder's first send. A newer
        version or an unsettled prior intent committed in between ends the child
        ``not_sent``: proven unsent, so nothing is resent. Once the send was
        entered, a later failure is ``uncertain`` as on every other path.

        If the hook cannot run, no request was made, but the journal has no
        closed reason for that: the row stays ``sending`` and is never resent.
        """
        if self._plan_guard is None:
            logger.error(
                "intent gateway v3 child has no plan guard: child_id=%s",
                child.child_id,
            )
            return GatewayOutcome(
                status="sending", child_id=child.child_id, outcome_not_recorded=True
            )
        live_submit = intent.account == "kis_live" and request.action == "submit"
        plan_deadline = None
        if live_submit:
            from app.services.execution_intent_gateway.plan_binding import (
                LIVE_PLAN_GUARD_BUDGET_SECONDS,
            )

            plan_deadline = (
                asyncio.get_running_loop().time() + LIVE_PLAN_GUARD_BUDGET_SECONDS
            )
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
        pending_ack = None
        cancellation_in_progress = False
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
                        "intent gateway not_sent not recorded: child_id=%s "
                        "error_class=%s",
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
            if live_submit:
                return await self._forward_live_and_record(
                    request, intent, child, decision, plan_deadline=plan_deadline
                )
            return await self._forward_and_record(request, intent, child, decision)
        except _LiveAckRecovery as exc:
            pending_ack = exc.acknowledgment
            cancellation_in_progress = exc.cancelled
        except asyncio.CancelledError:
            cancellation_in_progress = True
            raise
        finally:
            if not live_submit:
                await hook.__aexit__(None, None, None)
            else:
                # Release the plan lock before a potentially long journal retry.
                close = asyncio.ensure_future(hook.__aexit__(None, None, None))
                deadline = (
                    asyncio.get_running_loop().time()
                    + _LIVE_PLAN_GUARD_CLOSE_TIMEOUT_SECONDS
                )
                while not close.done():
                    try:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            close.cancel()
                            break
                        await asyncio.wait({close}, timeout=remaining)
                    except asyncio.CancelledError:
                        cancellation_in_progress = True
                        continue
                    except Exception:  # noqa: BLE001 - preserve the ACK
                        break
                if close.done():
                    _consume_guard_close(close)
                else:
                    # Do not let an unresponsive guard prevent the journal
                    # retry; cancellation asks the DB driver to invalidate it.
                    close.add_done_callback(_consume_guard_close)
                if cancellation_in_progress and pending_ack is None:
                    raise asyncio.CancelledError
        if pending_ack is not None:
            outcome, cancelled = await self._persist_ack(
                request, intent, child, pending_ack
            )
            if cancellation_in_progress or cancelled:
                raise asyncio.CancelledError
            return outcome
        raise RuntimeError("live cancellation lost its acknowledgment")

    async def _persist_ack(
        self, request: Child, intent: IntentSnapshot, child: ChildSnapshot, ack: Any
    ) -> tuple[GatewayOutcome, bool]:
        """Retry only the idempotent journal write until this ACK is durable."""
        from app.services.brokers.kis.order_id import normalize_broker_order_id

        delay = 0.05
        cancelled = False
        result = {
            "success": True,
            "ledger_id": None,
            "krx_fwdg_ord_orgno": ack.branch_no,
        }
        while True:
            try:
                async with asyncio.timeout(_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS):
                    recorded = await self._store.finish(
                        child.child_id,
                        state=ChildState.ACCEPTED,
                        broker_order_id=ack.order_id,
                        result=result,
                        now=self._clock(),
                    )
                    if recorded:
                        return GatewayOutcome(
                            status="accepted",
                            child_id=child.child_id,
                            broker_order_id=ack.order_id,
                            result=result,
                        ), cancelled
            except asyncio.CancelledError:
                cancelled = True
            except Exception as exc:  # noqa: BLE001 - commit may have succeeded
                logger.error(
                    "kis live ACK journal write failed: error_class=%s",
                    type(exc).__name__,
                )
            try:
                async with asyncio.timeout(_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS):
                    found = await self._store.read_child(request.idempotency_key)
                if found is not None:
                    found_intent, stored = found
                    if (
                        found_intent == intent.intent_id
                        and stored.child_id == child.child_id
                        and stored.request_digest == child.request_digest
                        and stored.state in (ChildState.ACCEPTED, ChildState.UNCERTAIN)
                        and normalize_broker_order_id(stored.broker_order_id)
                        == ack.order_id
                    ):
                        return GatewayOutcome(
                            status=stored.state.value,
                            child_id=stored.child_id,
                            broker_order_id=stored.broker_order_id,
                            result=stored.result,
                        ), cancelled
                logger.error("kis live ACK journal conflicts with existing child")
            except asyncio.CancelledError:
                cancelled = True
            except Exception as exc:  # noqa: BLE001 - retain ACK for a safe retry
                logger.error(
                    "kis live ACK journal retry: error_class=%s", type(exc).__name__
                )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                cancelled = True
            delay = min(delay * 2, 5.0)

    async def _forward_live_and_record(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
        *,
        plan_deadline: float | None,
    ) -> GatewayOutcome:
        """Do not let caller cancellation discard an already dispatched order."""
        from app.services.brokers.kis.domestic_attempt import (
            AttemptState,
            domestic_attempt,
        )
        from app.services.brokers.kis.order_id import normalize_broker_order_id

        with domestic_attempt() as attempt:
            attempt.plan_deadline = plan_deadline
            work = asyncio.create_task(
                self._forward_and_record(request, intent, child, decision)
            )
            try:
                outcome = await asyncio.shield(work)
                if attempt.acknowledgment is not None and outcome.outcome_not_recorded:
                    raise _LiveAckRecovery(attempt.acknowledgment, cancelled=False)
                return outcome
            except asyncio.CancelledError:
                if attempt.state is AttemptState.NOT_DISPATCHED:
                    work.cancel()
                # A second cancellation must not interrupt journal or ledger
                # recording after dispatch. No task is left running on return.
                while not work.done():
                    try:
                        await asyncio.shield(work)
                    except asyncio.CancelledError:
                        continue
                    except Exception:  # noqa: BLE001 - retain the cancellation
                        break
                outcome = None
                if not work.cancelled():
                    try:
                        outcome = work.result()
                    except Exception as exc:  # noqa: BLE001 - retain cancellation
                        logger.error(
                            "kis live cancelled work failed: error_class=%s",
                            type(exc).__name__,
                        )
                attempt.capture_acknowledgment()
                ack = attempt.acknowledgment
                if ack is not None and not (
                    outcome is not None
                    and not outcome.outcome_not_recorded
                    and normalize_broker_order_id(outcome.broker_order_id)
                    == ack.order_id
                    and outcome.status in ("accepted", "uncertain")
                ):
                    raise _LiveAckRecovery(ack, cancelled=True) from None
                raise

    async def _forward_and_record(
        self,
        request: Child,
        intent: IntentSnapshot,
        child: ChildSnapshot,
        decision: Decision,
    ) -> GatewayOutcome:
        venue = "upbit" if intent.account == UPBIT_LIVE_ACCOUNT else "kis"
        market = "crypto" if venue == "upbit" else "kr"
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

        needs_order_id = request.action != "cancel"
        accepted = forwarded.accepted and (
            forwarded.broker_order_id is not None or not needs_order_id
        )
        proven_unsent = (
            intent.account == "kis_live"
            and not accepted
            and forwarded.broker_order_id is None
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

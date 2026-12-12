"""hk 8793 — accept one child of a ``binance_spot_demo`` intent and forward it once.

The order of work is E1's (``gateway.py``) with the demo account's own checks:

1. The gateway's env gate and per-call confirm already passed (``IntentGateway``).
2. Reserve under the key lock and the intent row lock: replay a known key, or decide
   (:func:`decide_binance_child`) and commit the journal row. Nothing reaches the
   broker before that commit.
3. Forward once through :class:`BinanceDemoForwarder` (hk 8701's send path).
4. Record the outcome: ``accepted``, ``uncertain``, or ``not_sent`` when the request
   provably never left. A row left ``sending`` is never sent again.

There is no kill row and no mandate: the account trades play money, so the intent's
own caps, its plan version and its expiry are what bound it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from app.schemas.execution_intent import (
    AnyChild,
    BinanceDemoSubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.binance_demo_decisions import (
    BinanceDecision,
    BinanceFacts,
    decide_binance_child,
    not_sent_reason,
)
from app.services.execution_intent_gateway.binance_demo_store import (
    BinanceReservation,
)
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
    Refusal,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.gateway import (
    GatewayOutcome,
    _bounded_result,
    _refused,
    _replay,
)

logger = logging.getLogger(__name__)


class BinanceJournal(Protocol):
    async def account_of(self, intent_id: UUID) -> str | None: ...

    async def read_intent(self, intent_id: UUID) -> IntentSnapshot | None: ...

    async def reserve(
        self,
        request: AnyChild,
        *,
        request_digest: str,
        decide: Callable[
            [IntentSnapshot, list[ChildSnapshot], BinanceFacts], BinanceDecision
        ],
        now_fn: Callable[[], datetime],
    ) -> BinanceReservation: ...

    async def finish(
        self,
        child_id: int,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        now: datetime,
        refusal_reason: str | None = None,
    ) -> bool: ...


class DemoForwarder(Protocol):
    async def submit(
        self,
        intent: IntentSnapshot,
        request: BinanceDemoSubmitChild,
        *,
        child_id: int,
    ) -> ForwardResult: ...


class BinanceDemoGatewayPath:
    def __init__(
        self,
        *,
        store: BinanceJournal,
        forwarder: DemoForwarder | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._forwarder = forwarder
        self._clock = clock

    async def account_of(self, intent_id: UUID) -> str | None:
        return await self._store.account_of(intent_id)

    async def handle(self, request: AnyChild) -> GatewayOutcome:
        if self._forwarder is None:
            return _refused(Refusal.FORWARDER_UNAVAILABLE)

        def decide(
            intent: IntentSnapshot,
            children: list[ChildSnapshot],
            facts: BinanceFacts,
        ) -> BinanceDecision:
            # Read under the locks: a wait for them must not let an expired
            # authorization pass on a stale time.
            return decide_binance_child(
                request,
                intent=intent,
                children=children,
                facts=facts,
                now=self._clock(),
            )

        reservation = await self._store.reserve(
            request,
            request_digest=contract_digest(request),
            decide=decide,
            now_fn=self._clock,
        )
        if reservation.refusal_without_row is not None:
            return _refused(reservation.refusal_without_row)
        if reservation.conflict:
            return GatewayOutcome(status="conflict", reason="idempotency_key_reused")
        child = reservation.child
        if child is None:
            raise RuntimeError("binance demo store returned no child row")
        if not reservation.is_new:
            return _replay(child)
        decision = reservation.decision
        if decision is None or reservation.intent is None:
            raise RuntimeError("binance demo store returned an incomplete reservation")
        if decision.refusal is not None:
            return _refused(decision.refusal, child.child_id)
        assert isinstance(request, BinanceDemoSubmitChild)
        # A demo send is not abandoned when its caller goes away: the send and its
        # journal write finish on their own.
        from app.services.brokers.kis.live_tasks import track_live_task

        return await asyncio.shield(
            track_live_task(
                self._forward_and_record(request, reservation.intent, child)
            )
        )

    async def _forward_and_record(
        self,
        request: BinanceDemoSubmitChild,
        intent: IntentSnapshot,
        child: ChildSnapshot,
    ) -> GatewayOutcome:
        assert self._forwarder is not None
        try:
            forwarded = await self._forwarder.submit(
                intent, request, child_id=child.child_id
            )
        except Exception as exc:  # noqa: BLE001 - the send may have crossed the wire
            logger.error(
                "intent gateway binance demo forward raised: child_id=%s "
                "error_class=%s",
                child.child_id,
                type(exc).__name__,
            )
            forwarded = ForwardResult(
                accepted=False,
                broker_order_id=None,
                result={"error_class": type(exc).__name__},
            )
        reason: str | None = None
        broker_order_id = forwarded.broker_order_id
        if forwarded.not_sent_reason is not None:
            state = ChildState.NOT_SENT
            reason = not_sent_reason(forwarded.not_sent_reason)
            broker_order_id = None
        else:
            accepted = forwarded.accepted and broker_order_id is not None
            state = ChildState.ACCEPTED if accepted else ChildState.UNCERTAIN
        result = _bounded_result(forwarded.result)
        if result.get("error_code") == "claim_unconfirmed":
            # The lower claim commit may have succeeded. Preserve the sending
            # row so the resolver can prove absence under the child fence.
            return GatewayOutcome(
                status="sending",
                child_id=child.child_id,
                result=result,
                outcome_not_recorded=True,
            )
        try:
            recorded = await self._store.finish(
                child.child_id,
                state=state,
                broker_order_id=broker_order_id,
                result=result,
                now=self._clock(),
                refusal_reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 - the row stays sending, not resent
            logger.error(
                "intent gateway binance demo outcome not recorded: child_id=%s "
                "error_class=%s",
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
        if state is ChildState.NOT_SENT:
            return GatewayOutcome(
                status="refused", reason=reason, child_id=child.child_id, result=result
            )
        return GatewayOutcome(
            status=state.value,
            child_id=child.child_id,
            broker_order_id=broker_order_id,
            result=result,
        )

"""hk 8793 — forward one child of a ``binance_spot_demo`` intent to Binance Spot Demo.

There is no second send implementation: the order goes through hk 8701's
:class:`SpotDemoOrderService` (claim committed before the POST, deterministic client
order id, ``/order/test``, one POST, an uncertain send is never resent, fills only from
order lookup plus ``myTrades``). What this module adds is the E1 side of the contract:

* the proven-unsent checks read again just before the send (expiry, plan version,
  the Python executor's ownership of the plan, the demo switch and the account);
* the time in force: ``IOC`` for a buy and for a triggered reduce, so a send never
  leaves a resting order that this account has no way to cancel; ``GTC`` only for the
  resting take-profit of a ``pre_submit`` reduce;
* the closed mapping of the service's answer to ``accepted`` / ``not_sent`` /
  ``uncertain``; and
* a best-effort reconcile of the order just accepted, which books the fill from the
  broker's evidence (never from the submit answer).

The child key is the order's identity: the hk 8701 ``intent_key`` is a function of it,
so the client order id is a function of (key, order, UTC day) and a second attempt of
one key can only find its own row.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from app.schemas.execution_intent import (
    BINANCE_DEMO_ACCOUNT,
    BinanceDemoSubmitChild,
)
from app.services.execution_intent_gateway.binance_demo_decisions import (
    BinanceFacts,
    check_before_send,
    not_sent_reason,
)
from app.services.execution_intent_gateway.binance_demo_ids import (
    credential_fingerprint,
    e1_client_order_id,
)
from app.services.execution_intent_gateway.binance_demo_store import IntentRefused
from app.services.execution_intent_gateway.decisions import IntentSnapshot, Refusal
from app.services.execution_intent_gateway.forward_result import ForwardResult

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.brokers.binance.spot_demo.mcp_orders import (
        LedgerScope,
        SpotDemoOrderService,
    )

logger = logging.getLogger(__name__)

DEMO_ENABLED_ENV: Final = "BINANCE_SPOT_DEMO_ENABLED"
#: The keys of the hk 8701 answer a journal row keeps. The answer carries no secret,
#: and the journal bounds the rest.
_RESULT_KEYS: Final = (
    "status",
    "client_order_id",
    "broker_order_id",
    "broker_status",
    "ledger_state",
    "error_code",
    "error_class",
    "broker_code",
    "uncertain",
    "replayed",
)


@asynccontextmanager
async def default_ledger_scope() -> AsyncIterator[LedgerScope]:
    from app.core.db import AsyncSessionLocal
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.brokers.binance.spot_demo.mcp_orders import LedgerScope

    async with AsyncSessionLocal() as session:
        yield LedgerScope(
            ledger=BinanceDemoLedgerService(session),
            commit=session.commit,
            rollback=session.rollback,
        )


def default_client() -> Any:
    from app.services.brokers.binance.spot_demo.mcp_orders import (
        default_client_factory,
    )

    return default_client_factory()


def default_service() -> SpotDemoOrderService:
    from app.services.brokers.binance.spot_demo.mcp_orders import (
        SpotDemoOrderService,
        default_client_factory,
    )

    return SpotDemoOrderService(
        client_factory=default_client_factory,
        ledger_scope_factory=default_ledger_scope,
    )


def demo_enabled(environment: Mapping[str, str]) -> bool:
    return environment.get(DEMO_ENABLED_ENV) == "true"


def intent_key_of(child_key: str) -> str:
    """The hk 8701 ``intent_key`` (1-32 of ``[A-Za-z0-9_-]``) for one E1 child key."""
    return "e1" + hashlib.sha256(child_key.encode()).hexdigest()[:24]


def time_in_force(intent: IntentSnapshot) -> str:
    """``GTC`` for a resting take-profit only; every other order is immediate-or-cancel."""
    if (
        intent.side == "sell"
        and intent.level_plan_delivery == "pre_submit"
        and intent.level_plan_leg == "target"
    ):
        return "GTC"
    return "IOC"


def _bounded(answer: Mapping[str, Any]) -> dict[str, Any]:
    return {key: answer[key] for key in _RESULT_KEYS if key in answer}


def classify_answer(answer: Mapping[str, Any]) -> ForwardResult:
    """The service's answer as what it proves.

    ``accepted``: the broker gave an order id. ``not_sent``: the request provably
    never became an order (refused before the claim, ``/order/test`` refused, or a
    definite broker rejection). Anything else is ``uncertain`` and is never resent.
    """
    result = _bounded(answer)
    status = answer.get("status")
    code = answer.get("error_code")
    order_id = answer.get("broker_order_id")
    if answer.get("submitted") is True and isinstance(order_id, str) and order_id:
        # ``submitted_unrecorded`` is the same fact with a ledger update to repeat.
        return ForwardResult(accepted=True, broker_order_id=order_id, result=result)
    if answer.get("uncertain") is True or status == "uncertain":
        return ForwardResult(accepted=False, broker_order_id=None, result=result)
    if code == "intent_already_claimed":
        # An earlier attempt of this very key left a row: whatever it did is unknown.
        return ForwardResult(accepted=False, broker_order_id=None, result=result)
    if status in {"rejected", "rejected_pre_send"}:
        reason = answer.get("reason")
        manual_root = Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value
        return ForwardResult(
            accepted=False,
            broker_order_id=None,
            result=result,
            not_sent_reason=not_sent_reason(
                manual_root if reason == manual_root else "lower_guard_refused"
            ),
        )
    if isinstance(code, str):
        reason = {
            "balance_not_sufficient": "balance_not_sufficient",
            "demo_unavailable": "demo_unavailable",
            "account_mismatch": "account_mismatch",
            Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value: Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value,
        }.get(code)
        return ForwardResult(
            accepted=False,
            broker_order_id=None,
            result=result,
            not_sent_reason=not_sent_reason(reason),
        )
    return ForwardResult(accepted=False, broker_order_id=None, result=result)


class BinanceDemoForwarder:
    """The ``LiveForwarder`` of the Binance demo gateway path (it forwards play money)."""

    def __init__(
        self,
        *,
        service_factory: Callable[[], SpotDemoOrderService] = default_service,
        facts_before_send: Callable[[IntentSnapshot, str], Any],
        claim_is_owned: Callable[[AsyncSession, UUID, int, str, str], Awaitable[bool]],
        hold_send_facts: Callable[
            [IntentSnapshot, str, int], AbstractAsyncContextManager[BinanceFacts | None]
        ],
        client_factory: Callable[[], Any] = default_client,
        environment: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reconcile_after_send: bool = True,
    ) -> None:
        self._service_factory = service_factory
        self._facts_before_send = facts_before_send
        self._claim_is_owned = claim_is_owned
        self._hold_send_facts = hold_send_facts
        self._client_factory = client_factory
        self._environment = os.environ if environment is None else environment
        self._clock = clock
        self._reconcile = reconcile_after_send

    async def current_account_ref(self) -> str | None:
        """The fingerprint of the configured demo credentials, or ``None``."""
        try:
            client = self._client_factory()
        except Exception:  # noqa: BLE001 - an unreadable account cannot authorize
            return None
        try:
            return f"{BINANCE_DEMO_ACCOUNT}:{client.credential_fingerprint}"
        finally:
            await client.aclose()

    async def _unsent(self, reason: str, **detail: Any) -> ForwardResult:
        return ForwardResult(
            accepted=False,
            broker_order_id=None,
            result={"status": "not_sent", "reason": reason, **detail},
            not_sent_reason=not_sent_reason(reason),
        )

    async def submit(
        self,
        intent: IntentSnapshot,
        request: BinanceDemoSubmitChild,
        *,
        child_id: int,
    ) -> ForwardResult:
        if not demo_enabled(self._environment):
            return await self._unsent("demo_unavailable")
        quantity = Decimal(request.quantity_decimal)
        reason = await self._refusal(intent, request, child_id, quantity)
        if reason is not None:
            return await self._unsent(reason)
        account = await self.current_account_ref()
        if account is None:
            return await self._unsent("demo_unavailable")
        if account != intent.plan_account_ref:
            return await self._unsent("account_mismatch")
        order = {
            "symbol": intent.symbol,
            "side": intent.side.upper(),
            "order_type": "LIMIT",
            "qty": Decimal(request.quantity_decimal),
            "price": Decimal(request.limit_price_usdt),
            "time_in_force": time_in_force(intent),
            "intent_key": intent_key_of(request.idempotency_key),
        }
        from app.services.brokers.binance.spot_demo.mcp_orders import (
            OrderRefused,
            encode_approval_token,
            normalize_intent,
        )

        try:
            canonical = normalize_intent(**order).canonical()
        except OrderRefused:
            return await self._unsent("price_normalization_mismatch")
        token = encode_approval_token(canonical, now=self._clock())
        service = self._service_factory()

        async def check_claim(session: AsyncSession) -> None:
            try:
                owned = await self._claim_is_owned(
                    session,
                    intent.intent_id,
                    child_id,
                    request.idempotency_key,
                    intent.symbol,
                )
            except IntentRefused as exc:
                raise OrderRefused(exc.refusal.value, "E1 claim refused") from exc
            if not owned:
                raise OrderRefused("claim_ownership_lost", "caller lost ownership")

        final_guard_called = False
        try:
            async with AsyncExitStack() as send_scope:

                async def guard() -> str | None:
                    nonlocal final_guard_called
                    final_guard_called = True
                    return await self._refusal(
                        intent, request, child_id, quantity, send_scope=send_scope
                    )

                answer = await service.submit(
                    approval_hash=token,
                    dry_run=False,
                    confirm=True,
                    client_order_id=e1_client_order_id(request.idempotency_key),
                    claim_guard=check_claim,
                    expected_fingerprint=credential_fingerprint(account),
                    pre_send_guard=guard,
                    **order,
                )
        except Exception as exc:
            if final_guard_called:
                raise
            return ForwardResult(
                accepted=False,
                broker_order_id=None,
                result={
                    "error_code": "claim_unconfirmed",
                    "error_class": type(exc).__name__,
                },
            )
        if answer.get("error_code") == "claim_failed":
            return ForwardResult(
                accepted=False,
                broker_order_id=None,
                result={"error_code": "claim_unconfirmed"},
            )
        forwarded = classify_answer(answer)
        if forwarded.accepted and self._reconcile:
            client_order_id = answer.get("client_order_id")
            if isinstance(client_order_id, str) and client_order_id:
                forwarded = ForwardResult(
                    accepted=True,
                    broker_order_id=forwarded.broker_order_id,
                    result={
                        **forwarded.result,
                        "reconcile": await self._reconcile_once(
                            service, client_order_id
                        ),
                    },
                )
        return forwarded

    async def _refusal(
        self,
        intent: IntentSnapshot,
        request: BinanceDemoSubmitChild,
        child_id: int,
        quantity: Decimal,
        *,
        send_scope: AsyncExitStack | None = None,
    ) -> str | None:
        """The proven-unsent reason now, or ``None``. An unread fact refuses."""
        try:
            facts: BinanceFacts | None
            if send_scope is None:
                facts = await self._facts_before_send(intent, request.idempotency_key)
            else:
                facts = await send_scope.enter_async_context(
                    self._hold_send_facts(intent, request.idempotency_key, child_id)
                )
        except Exception as exc:  # noqa: BLE001 - an unread fact cannot authorize
            logger.error(
                "binance demo pre-send facts failed: child_id=%s error_class=%s",
                child_id,
                type(exc).__name__,
            )
            return "strategy_unavailable"
        if facts is None:
            return "lower_guard_refused"
        return check_before_send(
            intent, facts=facts, now=self._clock(), quantity=quantity
        )

    @staticmethod
    async def _reconcile_once(
        service: SpotDemoOrderService, client_order_id: str
    ) -> dict[str, Any]:
        """Book the order's fill from the broker's evidence, once, best effort.

        A failure here changes nothing about the send: the order is accepted and the
        resolver (or hk 8701's reconcile tool) books it later.
        """
        try:
            answer = await service.reconcile(
                client_order_id=client_order_id, dry_run=False, confirm=True
            )
        except Exception as exc:  # noqa: BLE001 - never turns an accepted send around
            return {"error_class": type(exc).__name__}
        rows = answer.get("results") or []
        first = rows[0] if rows and isinstance(rows[0], dict) else {}
        return {
            key: first[key]
            for key in ("action", "reason", "broker_status", "executed_qty")
            if key in first
        } or {"success": bool(answer.get("success"))}

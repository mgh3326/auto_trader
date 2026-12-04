"""Approved-strategy KR live orders through the existing KIS domestic path."""

from __future__ import annotations

import asyncio
import hmac
import logging
import math
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.execution_intent_gateway.decisions import (
    ChildState,
    IntentSnapshot,
    Refusal,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    arm_transaction_timeouts,
    check_live_strategy,
    kis_live_enabled,
)
from app.services.execution_intent_gateway.live_limits import within_stage_one_limit
from app.services.kis_mock_runner.control import KillMode, read_effective_kill_switch

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS = 10.0
LIVE_SEND_CLEANUP_TIMEOUT_SECONDS = 2.0
LIVE_SEND_DB_STATEMENT_TIMEOUT_MS = 15_000
LIVE_SEND_DB_IDLE_TIMEOUT_MS = 30_000


async def _arm_transaction_timeouts(session: Any) -> bool:
    """Bound a stranded authority transaction without relaxing stricter settings."""
    return await arm_transaction_timeouts(
        session,
        statement_limit_ms=LIVE_SEND_DB_STATEMENT_TIMEOUT_MS,
        idle_limit_ms=LIVE_SEND_DB_IDLE_TIMEOUT_MS,
        minimum_idle_ms=math.ceil(LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS * 1000) + 2_000,
    )


def _same_ref(expected: str | None, actual: str | None) -> bool:
    return bool(expected and actual and hmac.compare_digest(expected, actual))


def _krx_only(intent: IntentSnapshot) -> bool:
    return intent.venue == "krx" and intent.plan_venue == "KRX"


def _wire_account_ref() -> tuple[str | None, str | None]:
    """Fingerprint the account in the prepared request, without retaining it."""
    from app.core.config import settings
    from app.services.brokers.kis.pre_send import DOMESTIC_SEND_CONTEXT
    from app.services.kis_live_p2_dispatch import account_reference

    context = DOMESTIC_SEND_CONTEXT.get()
    if context is None:
        return None, None
    cano, product, venue = context[:3]
    return account_reference(settings, (cano, product)), venue


def _not_sent(reason: str) -> ForwardResult:
    return ForwardResult(False, None, {"success": False}, not_sent_reason=reason)


def _wire_terms() -> tuple[int | None, int | None]:
    from app.services.brokers.kis.pre_send import DOMESTIC_SEND_CONTEXT

    context = DOMESTIC_SEND_CONTEXT.get()
    if context is None:
        return None, None
    try:
        return int(context[3]), int(context[4])
    except (TypeError, ValueError):
        return None, None


def _wire_cancel_identity() -> tuple[str | None, str | None, str | None, str | None]:
    from app.services.brokers.kis.pre_send import DOMESTIC_SEND_CONTEXT

    context = DOMESTIC_SEND_CONTEXT.get()
    return context[5:] if context is not None else (None, None, None, None)


def _failed_attempt(attempt: Any, gate: Any) -> ForwardResult:
    from app.services.brokers.kis.domestic_attempt import AttemptState

    if attempt.state is AttemptState.REJECTED:
        return _not_sent(Refusal.BROKER_REJECTED.value)
    if attempt.state is AttemptState.NOT_DISPATCHED:
        return _not_sent(gate.refusal or Refusal.LOWER_GUARD_REFUSED.value)
    return ForwardResult(False, None, {"success": False})


async def _regular_order_is_open(
    intent: IntentSnapshot, order_id: str, quantity: int, price: int
) -> str | None:
    """Bind the cancellation to the current broker order's complete terms."""
    from app.services.brokers.kis import KISClient
    from app.services.brokers.kis.order_id import normalize_broker_order_id

    rows = await KISClient().inquire_korea_orders(is_mock=False)
    matches = []
    for raw in rows:
        row = {str(k).lower(): v for k, v in raw.items()}
        first = normalize_broker_order_id(row.get("odno"))
        alternate = normalize_broker_order_id(row.get("ord_no"))
        if first and alternate and first != alternate:
            if order_id in (first, alternate):
                return None
            continue
        if (first or alternate) != order_id:
            continue
        try:
            same_terms = (
                str(row.get("pdno") or "").strip() == intent.symbol
                and str(row.get("sll_buy_dvsn_cd") or "").strip()
                == ("02" if intent.side == "buy" else "01")
                and Decimal(str(row.get("ord_qty"))) == quantity
                and Decimal(str(row.get("ord_unpr"))) == price
            )
        except (InvalidOperation, ValueError):
            return None
        branch = str(row.get("ord_gno_brno") or "").strip()
        matches.append(branch if same_terms and branch else None)
    return matches[0] if len(matches) == 1 else None


class _EdgeGate:
    """Re-read authority at the HTTP edge and retain its registry lock until return."""

    def __init__(
        self,
        owner: KisLiveForwarder,
        intent: IntentSnapshot,
        *,
        cancel: bool,
        quantity: int | None = None,
        price: int | None = None,
    ):
        self.owner = owner
        self.intent = intent
        self.cancel = cancel
        self.passed = False
        self.refusal: str | None = None
        self.routed_venue: str | None = None
        self.quantity = quantity
        self.price = price
        self.order_no: str | None = None
        self.branch_no: str | None = None
        self.order_day: date | None = None
        self._session_cm: Any = None
        self._session: Any = None

    async def close(self) -> None:
        cm, session = self._session_cm, self._session
        self._session_cm = self._session = None
        if cm is None:
            return

        async def invalidate() -> None:
            if session is not None:
                try:
                    async with asyncio.timeout(LIVE_SEND_CLEANUP_TIMEOUT_SECONDS):
                        await session.invalidate()
                except Exception as exc:  # noqa: BLE001 - preserve the broker outcome
                    logger.warning(
                        "kis live session invalidation failed: error_class=%s",
                        type(exc).__name__,
                    )

        try:
            try:
                if session is not None:
                    async with asyncio.timeout(LIVE_SEND_CLEANUP_TIMEOUT_SECONDS):
                        await session.rollback()
            except Exception as exc:  # noqa: BLE001 - preserve the broker outcome
                logger.warning(
                    "kis live rollback failed: error_class=%s", type(exc).__name__
                )
                await invalidate()
        finally:
            try:
                async with asyncio.timeout(LIVE_SEND_CLEANUP_TIMEOUT_SECONDS):
                    await cm.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - preserve the broker outcome
                logger.warning(
                    "kis live session close failed: error_class=%s", type(exc).__name__
                )
                await invalidate()

    async def __call__(self) -> None:
        from app.services.brokers.kis.pre_send import PreSendFreshnessError

        if self.passed:
            raise RuntimeError("a second KIS mutation is not permitted")
        try:
            refusal = await self._check()
        except Exception as exc:  # noqa: BLE001 - an unreadable guard cannot authorize
            logger.error(
                "kis live edge check failed: error_class=%s", type(exc).__name__
            )
            refusal = Refusal.STRATEGY_UNAVAILABLE.value
        if refusal is not None:
            self.refusal = refusal
            raise PreSendFreshnessError((refusal,))
        from app.services.brokers.kis.domestic_attempt import current_attempt

        attempt = current_attempt()
        if attempt is not None and not self.cancel:
            attempt.requested_venue = self.routed_venue
        self.passed = True

    async def _check(self) -> str | None:
        if not kis_live_enabled(self.owner.environment):
            return Refusal.KIS_LIVE_DISABLED.value
        actual, route = _wire_account_ref()
        if not _same_ref(self.intent.plan_account_ref, actual):
            return Refusal.ACCOUNT_MISMATCH.value
        quantity, price = _wire_terms()
        if price != self.price or (not self.cancel and quantity != self.quantity):
            return Refusal.LOWER_GUARD_REFUSED.value
        if self.cancel and (
            quantity is None
            or self.quantity is None
            or not 0 < quantity <= self.quantity
            or self.order_day != self.owner.clock().astimezone(KST).date()
            or _wire_cancel_identity()
            != (self.intent.symbol, self.intent.side, self.order_no, self.branch_no)
        ):
            return Refusal.LOWER_GUARD_REFUSED.value
        if not _krx_only(self.intent) or route not in {"KRX", "SOR"}:
            return Refusal.VENUE_UNAVAILABLE.value
        self.routed_venue = route
        if self.cancel:
            return None
        if not await self.owner.session_allowed(self.intent):
            return Refusal.SESSION_CLOSED.value
        self._session_cm = self.owner.session_factory()
        self._session = await self._session_cm.__aenter__()
        if not await _arm_transaction_timeouts(self._session):
            return Refusal.STRATEGY_UNAVAILABLE.value
        reader = SqlStrategyReader(self._session, prove_send_lock=True)
        if not await check_live_strategy(
            reader, strategy=self.intent.strategy, market="kr"
        ):
            return Refusal.STRATEGY_NOT_LIVE.value
        if not await self.owner.session_allowed(self.intent):
            return Refusal.SESSION_CLOSED.value
        if self.intent.level_plan_id is None or self.intent.plan_version is None:
            return Refusal.PLAN_VERSION_STALE.value
        from app.services.execution_intent_gateway.level_plan_source import (
            latest_level_plan_version,
        )

        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:kr:{self.intent.symbol}"},
        )
        latest = await latest_level_plan_version(
            self._session, market="kr", symbol=self.intent.symbol
        )
        if latest != self.intent.plan_version:
            return Refusal.PLAN_VERSION_STALE.value
        try:
            kill = await self.owner.kill_switch.read_for_send(
                self._session, account="kis_live_kr"
            )
        except Exception as exc:  # noqa: BLE001 - a failed row lock is a freeze
            logger.error(
                "kis live control lock failed: error_class=%s", type(exc).__name__
            )
            return Refusal.SUBMISSIONS_KILLED.value
        if kill.mode is not KillMode.ACTIVE:
            return Refusal.SUBMISSIONS_KILLED.value
        if not await reader.send_lock_still_owned(
            self.intent.strategy, plan_symbol=self.intent.symbol
        ):
            return Refusal.STRATEGY_UNAVAILABLE.value
        # The checks below are synchronous and follow the last database wait.
        if not kis_live_enabled(self.owner.environment):
            return Refusal.KIS_LIVE_DISABLED.value
        if not self.owner._clock_in_session(self.intent):
            return Refusal.SESSION_CLOSED.value
        if self.owner.clock() >= self.intent.expires_at:
            return Refusal.AUTHORIZATION_EXPIRED.value
        actual, route = _wire_account_ref()
        if not _same_ref(self.intent.plan_account_ref, actual):
            return Refusal.ACCOUNT_MISMATCH.value
        if route != self.routed_venue:
            return Refusal.VENUE_UNAVAILABLE.value
        return None


class KisLiveForwarder:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        kill_switch: Any,
        journal: Any,
        environment: Mapping[str, str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        account_ref: Callable[[], str | None] | None = None,
        p2_journal: Callable[[], Any] | None = None,
        p2_submit: Callable[..., Any] | None = None,
    ) -> None:
        from app.services.kis_live_p2_adapter import configured_account_reference

        self.session_factory = session_factory
        self.kill_switch = kill_switch
        self.journal = journal
        self.environment = environment
        self.clock = clock
        self.account_ref = account_ref or configured_account_reference
        self._p2_journal = p2_journal
        self._p2_submit = p2_submit

    def p2_journal(self) -> Any:
        """The P2 shared journal an NXT submit claims through (hk 8288)."""
        if self._p2_journal is not None:
            return self._p2_journal()
        from app.services.kis_live_p2_journal import PilotJournal

        return PilotJournal()

    async def p2_submit(self, **kwargs: Any) -> dict[str, Any]:
        """The existing P2 transport; the only NXT send path."""
        if self._p2_submit is not None:
            return await self._p2_submit(**kwargs)
        from app.services.kis_live_p2_adapter import submit

        return await submit(**kwargs)

    def _clock_in_session(self, intent: IntentSnapshot) -> bool:
        from app.services.execution_intent_gateway.level_plan_issuer import (
            krx_session_close,
            krx_session_open,
        )

        now = self.clock().astimezone(KST)
        if intent.plan_venue == "KRX" and intent.plan_session == "krx_regular":
            status, closes = krx_session_close(now.date())
            opens = krx_session_open(now.date())
            return (
                status == "open"
                and opens is not None
                and closes is not None
                and opens <= now < closes
            )
        if intent.plan_venue == "NXT" and intent.plan_session in (
            "nxt_pre",
            "nxt_after",
        ):
            from app.services.kis_live_p2_evidence import session_deadlines

            status, _closes = krx_session_close(now.date())
            deadlines = session_deadlines(intent.plan_session, now)
            return status == "open" and deadlines.opens <= now < deadlines.closes
        return False

    async def session_allowed(self, intent: IntentSnapshot) -> bool:
        return self._clock_in_session(intent)

    async def _initial_refusal(
        self, intent: IntentSnapshot, *, cancel: bool
    ) -> str | None:
        if not kis_live_enabled(self.environment):
            return Refusal.KIS_LIVE_DISABLED.value
        if not cancel:
            try:
                async with self.session_factory() as session:
                    try:
                        live = await check_live_strategy(
                            SqlStrategyReader(session),
                            strategy=intent.strategy,
                            market="kr",
                        )
                    finally:
                        await session.rollback()
                if not live:
                    return Refusal.STRATEGY_NOT_LIVE.value
            except Exception as exc:  # noqa: BLE001 - unreadable authority is not approval
                logger.error(
                    "kis live strategy read failed: error_class=%s", type(exc).__name__
                )
                return Refusal.STRATEGY_UNAVAILABLE.value
        try:
            if not _same_ref(intent.plan_account_ref, self.account_ref()):
                return Refusal.ACCOUNT_MISMATCH.value
            if not cancel:
                if (
                    await read_effective_kill_switch(self.kill_switch)
                ).mode is not KillMode.ACTIVE:
                    return Refusal.SUBMISSIONS_KILLED.value
                if self.clock() >= intent.expires_at:
                    return Refusal.AUTHORIZATION_EXPIRED.value
                if not await self.session_allowed(intent):
                    return Refusal.SESSION_CLOSED.value
        except Exception as exc:  # noqa: BLE001 - no broker mutation was attempted
            logger.error(
                "kis live preflight failed: error_class=%s", type(exc).__name__
            )
            return Refusal.VENUE_UNAVAILABLE.value
        return None

    async def submit(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ForwardResult:
        from app.services.execution_intent_gateway.kis_live_nxt import (
            is_nxt_intent,
            submit_nxt,
        )

        if is_nxt_intent(intent):
            return await submit_nxt(self, intent, request)
        if not _krx_only(intent):
            return _not_sent(Refusal.VENUE_UNAVAILABLE.value)
        from app.services.brokers.kis.domestic_attempt import (
            current_attempt,
            domestic_attempt,
        )

        attempt = current_attempt()
        if attempt is not None:
            return await self._submit(intent, request, attempt)
        with domestic_attempt() as attempt:
            return await self._submit(intent, request, attempt)

    async def _submit(
        self, intent: IntentSnapshot, request: SubmitChild, attempt: Any
    ) -> ForwardResult:
        from app.mcp_server.tooling.order_execution import _place_order_impl
        from app.mcp_server.tooling.orders_kis_variants import (
            _check_toss_warnings_for_kis_buy,
        )
        from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker

        if not kis_live_enabled(self.environment):
            return _not_sent(Refusal.KIS_LIVE_DISABLED.value)
        if not within_stage_one_limit(
            "kis_live",
            quantity=request.quantity,
            price=Decimal(request.limit_price_krw),
        ):
            return _not_sent(Refusal.STAGE_ONE_CAP_EXCEEDED.value)
        refusal = await self._initial_refusal(intent, cancel=False)
        if refusal:
            return _not_sent(refusal)
        gate = _EdgeGate(
            self,
            intent,
            cancel=False,
            quantity=request.quantity,
            price=request.limit_price_krw,
        )
        attempt.expects_order_ack = True
        attempt.on_http_completion = gate.close
        attempt.authority_timeout_seconds = LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS
        tracker = OrderSendOutcomeTracker()
        result: dict[str, Any] = {}
        error_class: str | None = None
        try:
            if (
                intent.side == "buy"
                and not (await _check_toss_warnings_for_kis_buy(intent.symbol)).ok
            ):
                return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
            order = {
                "symbol": intent.symbol,
                "side": intent.side,
                "market": "kr",
                "order_type": "limit",
                "quantity": float(request.quantity),
                "price": float(request.limit_price_krw),
                "strategy": intent.strategy,
                "reason": f"intent_gateway:{intent.intent_id}",
                "thesis": f"intent {intent.intent_id}: strategy {intent.strategy}",
                "client_order_id": request.idempotency_key,
            }
            preview = await _place_order_impl(**order, dry_run=True)
            approval_hash = preview.get("approval_hash")
            if preview.get("success") is not True or not isinstance(approval_hash, str):
                return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
            result = await _place_order_impl(
                **order,
                dry_run=False,
                approval_hash=approval_hash,
                pre_send_hook=gate,
                send_outcome=tracker,
            )
        except Exception as exc:
            logger.error("kis live order failed: error_class=%s", type(exc).__name__)
            error_class = type(exc).__name__
        finally:
            await gate.close()
        ack = attempt.acknowledgment
        if not gate.passed or ack is None:
            return _failed_attempt(attempt, gate)
        from app.services.brokers.kis.order_id import normalize_broker_order_id

        order_id = normalize_broker_order_id(result.get("order_id"))
        if order_id is not None and order_id != ack.order_id:
            logger.error("kis live forward result conflicts with broker acknowledgment")
        safe = {
            "success": True,
            "requested_venue": gate.routed_venue,
            "broker_exchange": result.get("broker_exchange"),
            "krx_fwdg_ord_orgno": ack.branch_no,
            "ledger_id": result.get("ledger_id"),
        }
        if error_class is not None:
            safe["post_ack_error_class"] = error_class
        return ForwardResult(True, ack.order_id, safe)

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult:
        if not _krx_only(intent):
            return _not_sent(Refusal.VENUE_UNAVAILABLE.value)
        return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult:
        if not _krx_only(intent):
            return _not_sent(Refusal.VENUE_UNAVAILABLE.value)
        from app.services.brokers.kis.domestic_attempt import (
            current_attempt,
            domestic_attempt,
        )

        attempt = current_attempt()
        if attempt is not None:
            return await self._cancel(intent, request, broker_order_id, attempt)
        with domestic_attempt() as attempt:
            return await self._cancel(intent, request, broker_order_id, attempt)

    async def _cancel(
        self,
        intent: IntentSnapshot,
        request: CancelChild,
        broker_order_id: str,
        attempt: Any,
    ) -> ForwardResult:
        from app.mcp_server.tooling.orders_modify_cancel import cancel_order_impl

        refusal = await self._initial_refusal(intent, cancel=True)
        if refusal:
            return _not_sent(refusal)
        gate = _EdgeGate(self, intent, cancel=True)
        try:
            journal = await self.journal.read_intent_journal(intent.intent_id)
            target = (
                next(
                    (
                        row
                        for row in journal.children
                        if row.idempotency_key == request.target_idempotency_key
                    ),
                    None,
                )
                if journal
                else None
            )
            if (
                not target
                or target.action != "submit"
                or target.state is not ChildState.ACCEPTED
                or target.broker_order_id != broker_order_id
                or target.quantity is None
                or target.limit_price_krw is None
                or target.created_at.astimezone(KST).date()
                != self.clock().astimezone(KST).date()
            ):
                return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
            gate.price = target.limit_price_krw
            gate.quantity = target.quantity
            gate.order_no = broker_order_id
            gate.order_day = target.created_at.astimezone(KST).date()
            branch = await _regular_order_is_open(
                intent, broker_order_id, target.quantity, target.limit_price_krw
            )
            recorded_branch = (getattr(target, "result", None) or {}).get(
                "krx_fwdg_ord_orgno"
            )
            if not branch or (recorded_branch and str(recorded_branch) != branch):
                return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
            gate.branch_no = branch
            result = await cancel_order_impl(
                order_id=broker_order_id,
                symbol=intent.symbol,
                market="kr",
                pre_send_hook=gate,
            )
            accepted = result.get("success") is True
        except Exception as exc:
            logger.error(
                "kis live cancel failed: error_class=%s",
                type(exc).__name__,
            )
            return _failed_attempt(attempt, gate)
        finally:
            await gate.close()
        if not gate.passed or not attempt.accepted_response:
            return _failed_attempt(attempt, gate)
        return ForwardResult(
            accepted,
            broker_order_id if accepted else None,
            {"success": accepted, "requested_venue": gate.routed_venue},
        )

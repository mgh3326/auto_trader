"""Approved-strategy KR live orders through the existing KIS and P2 paths."""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.execution_intent_gateway.decisions import (
    ChildState,
    IntentSnapshot,
    Refusal,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    check_live_strategy,
    kis_live_enabled,
)
from app.services.execution_intent_gateway.live_limits import within_stage_one_limit
from app.services.kis_mock_runner.control import KillMode, read_effective_kill_switch

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")


def _same_ref(expected: str | None, actual: str | None) -> bool:
    return bool(expected and actual and hmac.compare_digest(expected, actual))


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

    rows = await KISClient().inquire_korea_orders(is_mock=False)
    matches = []
    for raw in rows:
        row = {str(k).lower(): v for k, v in raw.items()}
        if str(row.get("odno") or row.get("ord_no") or "").strip() != order_id:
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
                    await session.invalidate()
                except Exception as exc:  # noqa: BLE001 - preserve the broker outcome
                    logger.warning(
                        "kis live session invalidation failed: error_class=%s",
                        type(exc).__name__,
                    )

        try:
            if session is not None:
                await session.rollback()
        except Exception as exc:  # noqa: BLE001 - cleanup cannot discard a broker result
            logger.warning(
                "kis live rollback failed: error_class=%s", type(exc).__name__
            )
            await invalidate()
        try:
            await cm.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001 - cleanup cannot discard a broker result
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
        if route not in (
            {"NXT"} if self.intent.plan_venue == "NXT" else {"KRX", "SOR"}
        ):
            return Refusal.VENUE_UNAVAILABLE.value
        self.routed_venue = route
        if self.cancel:
            if self.intent.plan_venue == "NXT" and not self.owner._nxt_cancel_window(
                self.intent
            ):
                return Refusal.SESSION_CLOSED.value
            return None
        if not await self.owner.session_allowed(self.intent):
            return Refusal.SESSION_CLOSED.value
        self._session_cm = self.owner.session_factory()
        self._session = await self._session_cm.__aenter__()
        if not await check_live_strategy(
            SqlStrategyReader(self._session), strategy=self.intent.strategy, market="kr"
        ):
            return Refusal.STRATEGY_NOT_LIVE.value
        if not await self.owner.session_allowed(self.intent):
            return Refusal.SESSION_CLOSED.value
        if not kis_live_enabled(self.owner.environment):
            return Refusal.KIS_LIVE_DISABLED.value
        if (
            await read_effective_kill_switch(self.owner.kill_switch)
        ).mode is not KillMode.ACTIVE:
            return Refusal.SUBMISSIONS_KILLED.value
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
    ) -> None:
        from app.services.kis_live_p2_adapter import configured_account_reference

        self.session_factory = session_factory
        self.kill_switch = kill_switch
        self.journal = journal
        self.environment = environment
        self.clock = clock
        self.account_ref = account_ref or configured_account_reference

    def _clock_in_session(self, intent: IntentSnapshot) -> bool:
        from app.services.execution_intent_gateway.level_plan_issuer import (
            krx_session_close,
            krx_session_open,
        )
        from app.services.kis_live_p2_dispatch import GATE
        from app.services.kis_live_p2_evidence import session_deadlines
        from app.services.kis_live_p2_runner import ENDS, SYMBOLS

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
        if intent.plan_venue != "NXT" or intent.plan_session not in (
            "nxt_pre",
            "nxt_after",
        ):
            return False
        if (
            self.environment.get(GATE) != "true"
            or intent.symbol not in SYMBOLS
            or now.date() > ENDS
        ):
            return False
        deadlines = session_deadlines(intent.plan_session, now)
        return deadlines.opens <= now < deadlines.new_order_cutoff

    def _nxt_cancel_window(self, intent: IntentSnapshot) -> bool:
        from app.services.kis_live_p2_evidence import session_deadlines

        if intent.plan_session not in ("nxt_pre", "nxt_after"):
            return False
        now = self.clock().astimezone(KST)
        deadlines = session_deadlines(intent.plan_session, now)
        return deadlines.opens <= now < deadlines.cancel_cutoff

    async def session_allowed(self, intent: IntentSnapshot) -> bool:
        from app.services.kis_live_p2_adapter import active_session, nxt_eligible

        if not self._clock_in_session(intent):
            return False
        if intent.plan_venue == "KRX":
            return True
        now = self.clock().astimezone(KST)
        expected = "nxt_premarket" if intent.plan_session == "nxt_pre" else "nxt_after"
        return (
            await active_session(now) == expected
            and await nxt_eligible(intent.symbol, now)
            and self._clock_in_session(intent)
        )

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
        from app.services.brokers.kis.domestic_attempt import domestic_attempt

        with domestic_attempt() as attempt:
            return await self._submit(intent, request, attempt)

    async def _submit(
        self, intent: IntentSnapshot, request: SubmitChild, attempt: Any
    ) -> ForwardResult:
        from app.core.config import settings
        from app.mcp_server.tooling.order_execution import _place_order_impl
        from app.mcp_server.tooling.orders_kis_variants import (
            _check_toss_warnings_for_kis_buy,
        )
        from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker
        from app.services.kis_live_p2_dispatch import PilotDispatch, pilot_dispatch
        from app.services.kis_live_p2_limits import p2_order_quantity

        if not kis_live_enabled(self.environment):
            return _not_sent(Refusal.KIS_LIVE_DISABLED.value)
        if not within_stage_one_limit(
            "kis_live",
            quantity=request.quantity,
            price=Decimal(request.limit_price_krw),
        ):
            return _not_sent(Refusal.STAGE_ONE_CAP_EXCEEDED.value)
        if (
            intent.plan_venue == "NXT"
            and intent.side == "buy"
            and request.quantity != p2_order_quantity(request.limit_price_krw)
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
        tracker = OrderSendOutcomeTracker()
        try:
            if (
                intent.plan_venue == "NXT"
                and settings.order_approval_hash_mode == "off"
            ):
                return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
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
            if intent.plan_venue == "NXT":
                dispatch = PilotDispatch(
                    intent.symbol,
                    intent.side,
                    request.limit_price_krw,
                    gate,
                    account_ref=intent.plan_account_ref,
                    quantity=request.quantity,
                )
                with pilot_dispatch(dispatch, confirm=True):
                    result = await _place_order_impl(
                        **order,
                        dry_run=False,
                        approval_hash=approval_hash,
                        send_outcome=tracker,
                    )
            else:
                result = await _place_order_impl(
                    **order,
                    dry_run=False,
                    approval_hash=approval_hash,
                    pre_send_hook=gate,
                    send_outcome=tracker,
                )
        except Exception as exc:
            logger.error("kis live order failed: error_class=%s", type(exc).__name__)
            return _failed_attempt(attempt, gate)
        finally:
            await gate.close()
        if not gate.passed or not attempt.accepted_response:
            return _failed_attempt(attempt, gate)
        order_id = result.get("order_id")
        accepted = (
            result.get("success") is True
            and result.get("broker_status") == "accepted"
            and bool(order_id)
        )
        safe = {
            "success": accepted,
            "requested_venue": gate.routed_venue,
            "broker_exchange": result.get("broker_exchange"),
            "krx_fwdg_ord_orgno": result.get("krx_fwdg_ord_orgno"),
            "ledger_id": result.get("ledger_id"),
        }
        return ForwardResult(accepted, str(order_id) if accepted else None, safe)

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult:
        return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult:
        from app.services.brokers.kis.domestic_attempt import domestic_attempt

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
        from app.services.kis_live_p2_adapter import cancel as cancel_p2
        from app.services.kis_live_p2_evidence import BrokerOrderIdentity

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
            if intent.plan_venue == "NXT":
                branch = (target.result or {}).get("krx_fwdg_ord_orgno")
                if not branch:
                    return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
                gate.branch_no = str(branch)
                result = await cancel_p2(
                    identity=BrokerOrderIdentity(broker_order_id, str(branch)),
                    symbol=intent.symbol,
                    side=intent.side,
                    account_ref=intent.plan_account_ref,
                    price=target.limit_price_krw,
                    quantity=target.quantity,
                    confirm=True,
                    before_send=gate,
                )
                accepted = bool(result.get("odno"))
            else:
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

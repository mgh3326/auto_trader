"""E1 gateway forwarder for ``toss_live`` US level plan intents (hk 8463).

The gateway owns the journal (one child row per idempotency key, never resent),
so this forwarder only proves what one send did. It follows the KIS live
forwarder (hk 8219) and uses the Toss order path of hk 8243
(:class:`toss_live_us_forwarder.ToolTossBroker`): the existing Toss tool with its
loss-sell, warnings and opposite-pending guards and its accepted-only ledger.

Before the broker is touched: the Toss live US switch, the venue, the hk 8217
stage-one bound (1,500 USD in whole cents), the registry stage ``live`` for
market ``us``, the account fingerprint, the ``toss_live_us`` kill row, the
authorization expiry and the session. At the send edge (the Toss client calls
the hook right before its HTTP POST) all of it is read again under the
registry's send lock, the level plan version lock and the kill row lock, and the
hook admits exactly one HTTP attempt.

Session: the XNYS regular session. Pre/post open only when
``EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS`` lists them, and then only inside
the Toss market calendar's own pre/after window (an unreadable calendar refuses).
The day market never opens. Only whole-share limit orders are sent; amend is
refused.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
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
    toss_live_us_enabled,
    toss_live_us_extended_sessions,
)
from app.services.execution_intent_gateway.live_limits import within_stage_one_limit
from app.services.kis_mock_runner.control import KillMode, read_effective_kill_switch

logger = logging.getLogger(__name__)

ACCOUNT = "toss_live"
KILL_ACCOUNT = "toss_live_us"
MARKET = "us"
ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")
SEND_DB_STATEMENT_TIMEOUT_MS = 15_000
SEND_DB_IDLE_TIMEOUT_MS = 30_000
SEND_AUTHORITY_SECONDS = 10.0
CLEANUP_TIMEOUT_SECONDS = 2.0

#: ``(label, end)`` of the session a send may go out in, or ``None``.
Window = tuple[str, datetime]
CalendarReader = Callable[[str, date], Awaitable[Any]]


def _same_ref(expected: str | None, actual: str | None) -> bool:
    return bool(expected and actual and hmac.compare_digest(expected, actual))


def _not_sent(reason: str) -> ForwardResult:
    return ForwardResult(False, None, {"success": False}, not_sent_reason=reason)


def _us_only(intent: IntentSnapshot) -> bool:
    return (
        intent.account == ACCOUNT
        and intent.venue == MARKET
        and intent.plan_venue == "US"
        and intent.level_plan_id is not None
    )


def _usd(cents: int) -> Decimal:
    return (Decimal(cents) / 100).quantize(Decimal("0.01"))


async def _default_calendar(market: str, day: date) -> Any:
    from app.services.brokers.toss.market_calendar import get_toss_market_calendar

    return await get_toss_market_calendar(market, day)  # type: ignore[arg-type]


def _regular_window(now: datetime) -> Window | None:
    from app.services.execution_intent_gateway.level_plan_issuer import (
        us_session_close,
        us_session_open,
    )

    day = now.astimezone(ET).date()
    status, closes = us_session_close(day)
    opens = us_session_open(day)
    if status == "open" and opens is not None and closes is not None:
        if opens <= now < closes:
            return "regular", closes
    return None


def _extended_window(
    now: datetime, calendar: Any, allowed: frozenset[str]
) -> Window | None:
    from app.services.brokers.toss.market_calendar import (
        TossUsMarketDay,
        us_toss_session_for,
    )

    local = now.astimezone(KST)
    session = us_toss_session_for(local, calendar=calendar)
    if session not in allowed:
        return None
    for day in calendar.days:
        if not isinstance(day, TossUsMarketDay):
            continue
        window = day.pre_market if session == "pre" else day.after_market
        if window is not None and window.contains(local):
            return session, window.end
    return None


class _EdgeGate:
    """Re-read authority at the HTTP edge; one HTTP attempt; locks held until close."""

    def __init__(
        self,
        owner: TossLiveGatewayForwarder,
        intent: IntentSnapshot,
        window: Window,
        *,
        cancel: bool = False,
    ) -> None:
        self.owner = owner
        self.intent = intent
        self.window = window
        self.cancel = cancel
        self.attempts = 0
        self.passed = False
        self.refusal: str | None = None
        self._session_cm: Any = None
        self._session: Any = None

    async def close(self) -> None:
        cm, session = self._session_cm, self._session
        self._session_cm = self._session = None
        if cm is None:
            return
        try:
            if session is not None:
                async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                    await session.rollback()
        except Exception as exc:  # noqa: BLE001 - keep the broker outcome
            logger.warning(
                "toss live rollback failed: error_class=%s", type(exc).__name__
            )
        finally:
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                    await cm.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - keep the broker outcome
                logger.warning(
                    "toss live session close failed: error_class=%s", type(exc).__name__
                )

    async def __call__(self) -> None:
        from app.services.brokers.kis.pre_send import PreSendFreshnessError

        self.attempts += 1
        if self.attempts > 1:
            # The client may retry inside one call; a second POST is never allowed.
            raise PreSendFreshnessError(("toss_live_second_attempt",))
        try:
            refusal = await self._check()
        except Exception as exc:  # noqa: BLE001 - an unreadable guard cannot authorize
            logger.error(
                "toss live edge check failed: error_class=%s", type(exc).__name__
            )
            refusal = Refusal.STRATEGY_UNAVAILABLE.value
        if refusal is not None:
            self.refusal = refusal
            raise PreSendFreshnessError((refusal,))
        self.passed = True

    def _sync_refusal(self) -> str | None:
        owner = self.owner
        if not toss_live_us_enabled(owner.environment):
            return Refusal.TOSS_LIVE_US_DISABLED.value
        if not _same_ref(self.intent.plan_account_ref, owner.account_ref()):
            return Refusal.ACCOUNT_MISMATCH.value
        if self.cancel:
            return None
        now = owner.clock()
        if now >= self.window[1]:
            return Refusal.SESSION_CLOSED.value
        if now >= self.intent.expires_at:
            return Refusal.AUTHORIZATION_EXPIRED.value
        return None

    async def _check(self) -> str | None:
        refusal = self._sync_refusal()
        if refusal is not None or self.cancel:
            return refusal
        owner, intent = self.owner, self.intent
        self._session_cm = owner.session_factory()
        self._session = await self._session_cm.__aenter__()
        if not await arm_transaction_timeouts(
            self._session,
            statement_limit_ms=SEND_DB_STATEMENT_TIMEOUT_MS,
            idle_limit_ms=SEND_DB_IDLE_TIMEOUT_MS,
            minimum_idle_ms=math.ceil(SEND_AUTHORITY_SECONDS * 1000) + 2_000,
        ):
            return Refusal.STRATEGY_UNAVAILABLE.value
        reader = SqlStrategyReader(self._session, prove_send_lock=True)
        if not await check_live_strategy(
            reader, strategy=intent.strategy, market=MARKET
        ):
            return Refusal.STRATEGY_NOT_LIVE.value
        if intent.level_plan_id is None or intent.plan_version is None:
            return Refusal.PLAN_VERSION_STALE.value
        from app.services.execution_intent_gateway.level_plan_source import (
            latest_level_plan_version,
        )

        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:{MARKET}:{intent.symbol}"},
        )
        latest = await latest_level_plan_version(
            self._session, market=MARKET, symbol=intent.symbol
        )
        if latest != intent.plan_version:
            return Refusal.PLAN_VERSION_STALE.value
        try:
            kill = await owner.kill_switch.read_for_send(
                self._session, account=KILL_ACCOUNT
            )
        except Exception as exc:  # noqa: BLE001 - a failed row lock is a freeze
            logger.error(
                "toss live control lock failed: error_class=%s", type(exc).__name__
            )
            return Refusal.SUBMISSIONS_KILLED.value
        if kill.mode is not KillMode.ACTIVE:
            return Refusal.SUBMISSIONS_KILLED.value
        if not await reader.send_lock_still_owned(
            intent.strategy, plan_symbol=intent.symbol, plan_market=MARKET
        ):
            return Refusal.STRATEGY_UNAVAILABLE.value
        # Synchronous, after the last database wait.
        return self._sync_refusal()


class TossLiveGatewayForwarder:
    """``BrokerForwarder`` for the ``toss_live`` account of the E1 gateway."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        kill_switch: Any,
        journal: Any,
        environment: Mapping[str, str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        account_ref: Callable[[], str | None] | None = None,
        broker: Any = None,
        calendar: CalendarReader | None = None,
        client_order_id: Callable[[Any, int, Decimal], str] | None = None,
    ) -> None:
        from app.services.execution_intent_gateway import toss_live_us_forwarder as p

        self.session_factory = session_factory
        self.kill_switch = kill_switch
        self.journal = journal
        self.environment = environment
        self.clock = clock
        self.account_ref = account_ref or p.configured_account_reference
        self.broker = broker if broker is not None else p.ToolTossBroker()
        self.calendar = calendar or _default_calendar
        self.client_order_id = client_order_id or p._client_order_id

    async def session_window(self, now: datetime) -> Window | None:
        """The session ``now`` is in, if a live send may go out in it."""
        regular = _regular_window(now)
        if regular is not None:
            return regular
        allowed = toss_live_us_extended_sessions(self.environment)
        if not allowed:
            return None
        calendar = await self.calendar(MARKET, now.astimezone(KST).date())
        if calendar is None:
            return None
        return _extended_window(now, calendar, allowed)

    async def _initial_refusal(
        self, intent: IntentSnapshot
    ) -> tuple[str | None, Window | None]:
        if not toss_live_us_enabled(self.environment):
            return Refusal.TOSS_LIVE_US_DISABLED.value, None
        try:
            async with self.session_factory() as session:
                try:
                    live = await check_live_strategy(
                        SqlStrategyReader(session),
                        strategy=intent.strategy,
                        market=MARKET,
                    )
                finally:
                    await session.rollback()
            if not live:
                return Refusal.STRATEGY_NOT_LIVE.value, None
        except Exception as exc:  # noqa: BLE001 - unreadable authority is not approval
            logger.error(
                "toss live strategy read failed: error_class=%s", type(exc).__name__
            )
            return Refusal.STRATEGY_UNAVAILABLE.value, None
        try:
            if not _same_ref(intent.plan_account_ref, self.account_ref()):
                return Refusal.ACCOUNT_MISMATCH.value, None
            if (
                await read_effective_kill_switch(self.kill_switch)
            ).mode is not KillMode.ACTIVE:
                return Refusal.SUBMISSIONS_KILLED.value, None
            now = self.clock()
            if now >= intent.expires_at:
                return Refusal.AUTHORIZATION_EXPIRED.value, None
            window = await self.session_window(now)
            if window is None:
                return Refusal.SESSION_CLOSED.value, None
        except Exception as exc:  # noqa: BLE001 - no broker mutation was attempted
            logger.error(
                "toss live preflight failed: error_class=%s", type(exc).__name__
            )
            return Refusal.VENUE_UNAVAILABLE.value, None
        return None, window

    async def submit(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ForwardResult:
        from app.services.execution_intent_gateway.toss_live_us_forwarder import (
            BROKER_REJECTED,
            LOWER_GUARD_REFUSED,
            TossUsOrder,
            classify_submit,
        )

        if not toss_live_us_enabled(self.environment):
            return _not_sent(Refusal.TOSS_LIVE_US_DISABLED.value)
        if not _us_only(intent):
            return _not_sent(Refusal.VENUE_UNAVAILABLE.value)
        quantity, cents = request.quantity, request.limit_price_krw
        if not within_stage_one_limit(ACCOUNT, quantity=quantity, price=Decimal(cents)):
            return _not_sent(Refusal.STAGE_ONE_CAP_EXCEEDED.value)
        refusal, window = await self._initial_refusal(intent)
        if refusal is not None or window is None:
            return _not_sent(refusal or Refusal.SESSION_CLOSED.value)
        price = _usd(cents)
        order = TossUsOrder(
            intent_id=str(intent.intent_id),
            idempotency_key=request.idempotency_key,
            strategy=intent.strategy,
            account=ACCOUNT,
            account_ref=intent.plan_account_ref or "",
            symbol=intent.symbol,
            side=intent.side,
            order_type="limit",
            quantity=quantity,
            limit_price=price,
            expires_at=intent.expires_at,
        )
        cid = self.client_order_id(order, quantity, price)
        gate = _EdgeGate(self, intent, window)
        result: dict[str, Any] = {}
        error_class: str | None = None
        try:
            result = await self.broker.place(
                order, quantity=quantity, price=price, client_order_id=cid, hook=gate
            )
        except Exception as exc:  # noqa: BLE001 - not proof of no send
            error_class = type(exc).__name__
            logger.error("toss live order failed: error_class=%s", error_class)
        finally:
            await gate.close()
        if not gate.passed:
            # The hook runs right before the POST: nothing reached Toss.
            return _not_sent(gate.refusal or LOWER_GUARD_REFUSED)
        if error_class is not None:
            return ForwardResult(
                False,
                None,
                {"success": False, "error_class": error_class, "session": window[0]},
            )
        state, order_id, reason = classify_submit(
            result, hook_attempts=gate.attempts, hook_passed=gate.passed, cid=cid
        )
        safe = {
            "success": state == "accepted",
            "session": window[0],
            "client_order_id": cid,
            "ledger_id": result.get("ledger_id"),
        }
        if state == "not_sent" and reason == BROKER_REJECTED:
            return ForwardResult(
                False, None, safe, not_sent_reason=Refusal.BROKER_REJECTED.value
            )
        if state != "accepted" or order_id is None:
            return ForwardResult(False, None, safe)
        if result.get("success") is not True or result.get("ledger_id") is None:
            # The order exists; without its accepted-only ledger row it is kept
            # uncertain (with its order id) until the ledger is proven.
            safe["ledger_missing"] = True
            return ForwardResult(False, order_id, safe)
        return ForwardResult(True, order_id, safe)

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult:
        return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult:
        """Cancel this intent's own accepted submit, once, at any hour."""
        if not toss_live_us_enabled(self.environment):
            return _not_sent(Refusal.TOSS_LIVE_US_DISABLED.value)
        if not _us_only(intent):
            return _not_sent(Refusal.VENUE_UNAVAILABLE.value)
        try:
            if not _same_ref(intent.plan_account_ref, self.account_ref()):
                return _not_sent(Refusal.ACCOUNT_MISMATCH.value)
            journal = await self.journal.read_intent_journal(intent.intent_id)
        except Exception as exc:  # noqa: BLE001 - nothing was sent
            logger.error(
                "toss live cancel preflight failed: error_class=%s", type(exc).__name__
            )
            return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
        target = next(
            (
                row
                for row in (journal.children if journal else ())
                if row.idempotency_key == request.target_idempotency_key
            ),
            None,
        )
        if (
            target is None
            or target.action != "submit"
            or target.state is not ChildState.ACCEPTED
            or target.broker_order_id != broker_order_id
        ):
            return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
        gate = _EdgeGate(self, intent, ("cancel", intent.expires_at), cancel=True)
        try:
            result = await self.broker.cancel(broker_order_id, hook=gate)
        except Exception as exc:  # noqa: BLE001
            logger.error("toss live cancel failed: error_class=%s", type(exc).__name__)
            if not gate.passed:
                return _not_sent(gate.refusal or Refusal.LOWER_GUARD_REFUSED.value)
            return ForwardResult(False, None, {"success": False})
        if not gate.passed:
            return _not_sent(gate.refusal or Refusal.LOWER_GUARD_REFUSED.value)
        accepted = gate.attempts == 1 and result.get("success") is True
        return ForwardResult(
            accepted, broker_order_id if accepted else None, {"success": accepted}
        )

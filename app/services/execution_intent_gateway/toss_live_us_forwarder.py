"""E1 forwarder for ``toss_live`` US equities, XNYS regular session only (hk 8243).

The shape follows the KIS live forwarder (hk 8219) and the P2 Toss adapter
(hk 7435):

* a default-off gateway gate, ``EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED``
  (exactly ``"true"``), plus a per-call ``confirm``;
* the claim is committed to the journal before the broker call, and one claim
  sends at most once (the pre-send hook refuses a second HTTP attempt);
* a repeated key replays the first answer; ``sending``/``uncertain`` is never
  resent and is resolved only by looking the order up by its clientOrderId;
* ``accepted`` needs a Toss ``orderId`` and the matching clientOrderId echo;
* the order goes through the existing Toss tool (``_toss_place_order_impl``), so
  the loss-sell guard, the warnings guard and the opposite-pending pre-check stay
  in the path, and ``toss_live_order_ledger`` is written by its service only
  (accepted-only); fills stay ``toss_reconcile``'s;
* ``begin_shutdown`` stops every submit that has not reached the send edge.

Only integer-quantity limit orders in the XNYS regular session are forwarded.
Pre/post/day sessions, market orders, notional (``orderAmount``) orders and
fractional quantities are refused before any broker call; amend is refused.

The intent schema, its storage and issuance for ``toss_live`` are the hk
follow-up that this forwarder unblocks; the journal here is a protocol.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

TOSS_LIVE_US_GATE_ENV = "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED"
ACCOUNT = "toss_live"
MARKET = "equity_us"
STRATEGY_REASON = "intent_gateway:toss_live_us"
SAFE_ORDER_ID = re.compile(r"[A-Za-z0-9_\-]{1,64}")
ET = ZoneInfo("America/New_York")
# Statuses on which Toss answered the order request itself with a refusal.
# 408/409/429 and 5xx stay ambiguous (hk 7435).
_REFUSED_STATUSES = frozenset({400, 401, 403, 404, 422})

Side = Literal["buy", "sell"]
State = Literal["sending", "accepted", "not_sent", "uncertain"]

# Closed refusal / not-sent reasons of this forwarder.
GATE_DISABLED = "toss_live_us_disabled"
CONFIRM_REQUIRED = "confirm_required"
STOPPING = "gateway_stopping"
SESSION_UNSUPPORTED = "session_unsupported"
MARKET_ORDER_UNSUPPORTED = "market_order_unsupported"
NOTIONAL_UNSUPPORTED = "notional_unsupported"
FRACTIONAL_UNSUPPORTED = "fractional_unsupported"
PRICE_INVALID = "price_invalid"
AMEND_UNSUPPORTED = "amend_unsupported"
AUTHORIZATION_EXPIRED = "authorization_expired"
ACCOUNT_MISMATCH = "account_mismatch"
ACCOUNT_UNSUPPORTED = "account_unsupported"
LOWER_GUARD_REFUSED = "lower_guard_refused"
BROKER_REJECTED = "broker_rejected"
TARGET_NOT_OWN = "target_not_own_accepted_order"
KEY_CONFLICT = "idempotency_key_reused"


def toss_live_us_enabled(environment: Mapping[str, str]) -> bool:
    return environment.get(TOSS_LIVE_US_GATE_ENV) == "true"


def regular_session_open(now: datetime) -> bool:
    """XNYS regular hours (early closes honored); every other session refuses."""
    from app.mcp_server.tooling.market_session import (
        US_SESSION_REGULAR,
        us_market_session,
    )

    return us_market_session(now) == US_SESSION_REGULAR


def account_reference(settings: Any) -> str:
    """Stable HMAC of the Toss client identity and the pinned account sequence."""
    seq = getattr(settings, "toss_api_account_seq", None)
    client = getattr(settings, "toss_api_client_id", None) or getattr(
        settings, "toss_token_namespace_fp", None
    )
    if type(seq) is not int or not client:
        raise PermissionError("toss_live requires TOSS_API_ACCOUNT_SEQ and a client")
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"e1:toss_live_us:{client}:{seq}".encode(),
        hashlib.sha256,
    ).hexdigest()


def configured_account_reference() -> str | None:
    from app.core.config import settings

    try:
        return account_reference(settings)
    except PermissionError:
        return None


@dataclass(frozen=True, slots=True)
class TossUsOrder:
    """One submit as the gateway authorized it. Prices are USD decimals."""

    intent_id: str
    idempotency_key: str
    strategy: str
    account: str
    account_ref: str
    symbol: str
    side: Side
    order_type: str
    quantity: Any
    limit_price: Any
    expires_at: datetime
    order_amount: Any = None


@dataclass(frozen=True, slots=True)
class ClaimRecord:
    idempotency_key: str
    action: Literal["submit", "cancel"]
    digest: str
    state: State
    symbol: str
    side: str
    quantity: int | None = None
    limit_price: Decimal | None = None
    client_order_id: str | None = None
    broker_order_id: str | None = None
    reason: str | None = None
    claimed_at: datetime | None = None
    target_key: str | None = None


@dataclass(frozen=True, slots=True)
class Answer:
    status: State | Literal["refused", "conflict"]
    reason: str | None = None
    broker_order_id: str | None = None
    client_order_id: str | None = None
    replayed: bool = False


class ClaimJournal(Protocol):
    """The durable claim store. ``claim`` commits the row before it returns."""

    async def claim(self, record: ClaimRecord) -> tuple[ClaimRecord, bool]:
        """Insert ``record`` or return the existing row; ``True`` when inserted."""
        ...

    async def finish(self, record: ClaimRecord) -> None: ...

    async def get(self, idempotency_key: str) -> ClaimRecord | None: ...


class TossBroker(Protocol):
    async def place(
        self,
        order: TossUsOrder,
        *,
        quantity: int,
        price: Decimal,
        client_order_id: str,
        hook: Callable[[], Awaitable[None]],
    ) -> dict[str, Any]: ...

    async def cancel(
        self, order_id: str, *, hook: Callable[[], Awaitable[None]]
    ) -> dict[str, Any]: ...

    async def orders_by_client_id(
        self, *, symbol: str, client_order_id: str, around: datetime
    ) -> list[Any]: ...

    async def ensure_ledger(self, record: ClaimRecord, order_id: str) -> bool: ...


@dataclass(slots=True)
class _OnceHook:
    """Re-check authority at the send edge, and allow exactly one HTTP attempt."""

    owner: TossLiveUsForwarder
    order_expires_at: datetime | None
    on_pass: Callable[[], None] | None = None
    attempts: int = 0
    passed: bool = False

    async def __call__(self) -> None:
        self.attempts += 1
        if self.attempts > 1:
            raise PermissionError("toss_live US: a second mutation is not permitted")
        refusal = self.owner._edge_refusal(self.order_expires_at)
        if refusal is not None:
            raise PermissionError(f"toss_live US refused at send edge: {refusal}")
        self.passed = True


def _int_quantity(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0 or dec != dec.to_integral_value():
        return None
    return int(dec)


def _price(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() and dec > 0 else None


def shape_refusal(order: TossUsOrder) -> str | None:
    """Only integer-quantity limit orders; nothing else reaches the broker."""
    if order.account != ACCOUNT:
        return ACCOUNT_UNSUPPORTED
    if str(order.order_type).lower() != "limit":
        return MARKET_ORDER_UNSUPPORTED
    if order.order_amount is not None:
        return NOTIONAL_UNSUPPORTED
    if _int_quantity(order.quantity) is None:
        return FRACTIONAL_UNSUPPORTED
    if _price(order.limit_price) is None:
        return PRICE_INVALID
    if order.side not in ("buy", "sell"):
        return LOWER_GUARD_REFUSED
    return None


def _plain(value: Decimal) -> str:
    """The Toss tool's decimal text (``_stringify_decimal``): 150.50 -> "150.5"."""
    return f"{value.normalize():f}"


def _digest(order: TossUsOrder) -> str:
    raw = "|".join(
        [
            order.intent_id,
            order.symbol,
            order.side,
            str(_int_quantity(order.quantity)),
            _plain(_price(order.limit_price) or Decimal(0)),
        ]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def classify_submit(
    result: dict[str, Any], *, hook_attempts: int, hook_passed: bool, cid: str
) -> tuple[State, str | None, str | None]:
    """Name the broker outcome; anything not proven stays ``uncertain``.

    ``accepted`` needs one HTTP attempt, a safe Toss ``orderId`` and the
    clientOrderId echo equal to the claim's. A refusal before the send edge
    (a lower guard returned before calling the hook) is ``not_sent``.
    """
    if hook_attempts == 0:
        return "not_sent", None, LOWER_GUARD_REFUSED
    order_id = result.get("order_id")
    accepted = (
        hook_attempts == 1
        and hook_passed
        and result.get("mutation_sent") is True
        and isinstance(order_id, str)
        and SAFE_ORDER_ID.fullmatch(order_id) is not None
        and result.get("client_order_id") == cid
    )
    if accepted:
        return "accepted", order_id, None
    if hook_attempts == 1 and not hook_passed:
        return "not_sent", None, LOWER_GUARD_REFUSED
    if (
        hook_attempts == 1
        and order_id is None
        and result.get("status_code") in _REFUSED_STATUSES
    ):
        return "not_sent", None, BROKER_REJECTED
    return "uncertain", None, None


def _client_order_id(order: TossUsOrder, quantity: int, price: Decimal) -> str:
    """ROB-651 deterministic clientOrderId bound to the claim key."""
    from app.mcp_server.tooling.toss_approval import (
        build_canonical_payload,
        derive_client_order_id,
    )

    canonical = build_canonical_payload(
        market="us",
        symbol=order.symbol,
        side=order.side,
        order_type="limit",
        time_in_force="DAY",
        quantity=str(quantity),
        price=_plain(price),
        order_amount=None,
    )
    return derive_client_order_id(
        canonical, market="us", now=datetime.now(UTC), rung=order.idempotency_key
    )


@dataclass
class TossLiveUsForwarder:
    journal: ClaimJournal
    broker: TossBroker
    environment: Mapping[str, str]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    account_ref: Callable[[], str | None] = configured_account_reference
    session_open: Callable[[datetime], bool] = regular_session_open
    client_order_id: Callable[[TossUsOrder, int, Decimal], str] = _client_order_id
    _stopping: bool = field(default=False, init=False)

    def begin_shutdown(self) -> None:
        """No submit that has not reached the send edge is sent after this."""
        self._stopping = True

    def _edge_refusal(self, expires_at: datetime | None) -> str | None:
        if not toss_live_us_enabled(self.environment):
            return GATE_DISABLED
        if expires_at is not None:
            if self._stopping:
                return STOPPING
            now = self.clock()
            if not self.session_open(now):
                return SESSION_UNSUPPORTED
            if now >= expires_at:
                return AUTHORIZATION_EXPIRED
        return None

    async def submit(self, order: TossUsOrder, *, confirm: bool) -> Answer:
        if not toss_live_us_enabled(self.environment):
            return Answer("refused", GATE_DISABLED)
        if confirm is not True:
            return Answer("refused", CONFIRM_REQUIRED)
        refusal = shape_refusal(order)
        if refusal is not None:
            return Answer("refused", refusal)
        quantity = _int_quantity(order.quantity)
        price = _price(order.limit_price)
        assert quantity is not None and price is not None
        existing = await self.journal.get(order.idempotency_key)
        if existing is not None:
            return self._replay(existing, _digest(order))
        if self._stopping:
            return Answer("refused", STOPPING)
        now = self.clock()
        if not self.session_open(now):
            return Answer("refused", SESSION_UNSUPPORTED)
        if now >= order.expires_at:
            return Answer("refused", AUTHORIZATION_EXPIRED)
        try:
            actual_ref = self.account_ref()
        except Exception as exc:  # noqa: BLE001 - unreadable identity refuses
            logger.error("toss_live account ref failed: %s", type(exc).__name__)
            actual_ref = None
        if not (actual_ref and hmac.compare_digest(order.account_ref, actual_ref)):
            return Answer("refused", ACCOUNT_MISMATCH)
        cid = self.client_order_id(order, quantity, price)
        record, inserted = await self.journal.claim(
            ClaimRecord(
                idempotency_key=order.idempotency_key,
                action="submit",
                digest=_digest(order),
                state="sending",
                symbol=order.symbol,
                side=order.side,
                quantity=quantity,
                limit_price=price,
                client_order_id=cid,
                claimed_at=now,
            )
        )
        if not inserted:
            return self._replay(record, _digest(order))
        hook = _OnceHook(self, order.expires_at)
        result: dict[str, Any] = {}
        try:
            result = await self.broker.place(
                order, quantity=quantity, price=price, client_order_id=cid, hook=hook
            )
        except Exception as exc:  # noqa: BLE001 - an exception is not proof of no send
            logger.error("toss_live US place failed: %s", type(exc).__name__)
            if not hook.passed:
                return await self._finish(record, "not_sent", None, LOWER_GUARD_REFUSED)
            return await self._finish(record, "uncertain", None, None)
        state, order_id, reason = classify_submit(
            result, hook_attempts=hook.attempts, hook_passed=hook.passed, cid=cid
        )
        if state == "accepted" and (
            result.get("success") is not True or result.get("ledger_id") is None
        ):
            # The order exists but the tool did not prove its accepted-only
            # ledger row; write it through the service, else leave it for resolve.
            try:
                ledgered = await self.broker.ensure_ledger(record, order_id)
            except Exception as exc:  # noqa: BLE001 - resolve repairs it later
                logger.error(
                    "toss_live US ledger repair failed: %s", type(exc).__name__
                )
                ledgered = False
            if not ledgered:
                return await self._finish(record, "uncertain", None, None)
        return await self._finish(record, state, order_id, reason)

    async def _finish(
        self,
        record: ClaimRecord,
        state: State,
        order_id: str | None,
        reason: str | None,
    ) -> Answer:
        done = replace(record, state=state, broker_order_id=order_id, reason=reason)
        try:
            await self.journal.finish(done)
        except Exception as exc:  # noqa: BLE001 - stays sending, never resent
            logger.error("toss_live US outcome not recorded: %s", type(exc).__name__)
            return Answer("sending", None, None, record.client_order_id)
        return Answer(state, reason, order_id, record.client_order_id)

    @staticmethod
    def _replay(record: ClaimRecord, digest: str) -> Answer:
        if record.digest != digest:
            return Answer("conflict", KEY_CONFLICT)
        return Answer(
            record.state,
            record.reason,
            record.broker_order_id,
            record.client_order_id,
            replayed=True,
        )

    async def resolve(self, idempotency_key: str) -> Answer:
        """Bind a ``sending``/``uncertain`` submit only by its clientOrderId.

        Nothing is resent. Zero or several matches keep the claim unresolved:
        an absent order is not proof that nothing was sent.
        """
        record = await self.journal.get(idempotency_key)
        if record is None or record.action != "submit":
            return Answer("refused", TARGET_NOT_OWN)
        if record.state not in ("sending", "uncertain"):
            return self._replay(record, record.digest)
        assert record.client_order_id is not None and record.claimed_at is not None
        orders = await self.broker.orders_by_client_id(
            symbol=record.symbol,
            client_order_id=record.client_order_id,
            around=record.claimed_at,
        )
        found = [
            o
            for o in orders
            if getattr(o, "client_order_id", None) == record.client_order_id
        ]
        if len(found) != 1 or not _matches(record, found[0]):
            return Answer("uncertain", None, None, record.client_order_id)
        order_id = found[0].order_id
        if not await self.broker.ensure_ledger(record, order_id):
            return Answer("uncertain", None, None, record.client_order_id)
        return await self._finish(record, "accepted", order_id, None)

    async def amend(self, *_: Any, **__: Any) -> Answer:
        return Answer("refused", AMEND_UNSUPPORTED)

    async def cancel(
        self, *, idempotency_key: str, target_key: str, confirm: bool
    ) -> Answer:
        """Cancel only this forwarder's own accepted submit, once."""
        if not toss_live_us_enabled(self.environment):
            return Answer("refused", GATE_DISABLED)
        if confirm is not True:
            return Answer("refused", CONFIRM_REQUIRED)
        digest = hashlib.sha256(f"cancel|{target_key}".encode()).hexdigest()
        existing = await self.journal.get(idempotency_key)
        if existing is not None:
            return self._replay(existing, digest)
        target = await self.journal.get(target_key)
        if (
            target is None
            or target.action != "submit"
            or target.state != "accepted"
            or not target.broker_order_id
        ):
            return Answer("refused", TARGET_NOT_OWN)
        record, inserted = await self.journal.claim(
            ClaimRecord(
                idempotency_key=idempotency_key,
                action="cancel",
                digest=digest,
                state="sending",
                symbol=target.symbol,
                side=target.side,
                broker_order_id=target.broker_order_id,
                claimed_at=self.clock(),
                target_key=target_key,
            )
        )
        if not inserted:
            return self._replay(record, digest)
        hook = _OnceHook(self, None)
        try:
            result = await self.broker.cancel(target.broker_order_id, hook=hook)
        except Exception as exc:  # noqa: BLE001
            logger.error("toss_live US cancel failed: %s", type(exc).__name__)
            if not hook.passed:
                return await self._finish(record, "not_sent", None, LOWER_GUARD_REFUSED)
            return await self._finish(record, "uncertain", None, None)
        if not hook.passed:
            return await self._finish(record, "not_sent", None, LOWER_GUARD_REFUSED)
        if hook.attempts == 1 and result.get("success") is True:
            return await self._finish(record, "accepted", target.broker_order_id, None)
        return await self._finish(record, "uncertain", None, None)


def _matches(record: ClaimRecord, order: Any) -> bool:
    try:
        return (
            order.symbol == record.symbol
            and str(order.side).upper() == record.side.upper()
            and str(order.order_type).upper() == "LIMIT"
            and Decimal(str(order.price)) == record.limit_price
            and Decimal(str(order.quantity)) == Decimal(record.quantity or 0)
            and isinstance(order.order_id, str)
            and SAFE_ORDER_ID.fullmatch(order.order_id) is not None
        )
    except (InvalidOperation, ValueError, AttributeError):
        return False


class ToolTossBroker:
    """The real path: the existing Toss MCP tool with its guards and ledger."""

    async def place(
        self,
        order: TossUsOrder,
        *,
        quantity: int,
        price: Decimal,
        client_order_id: str,
        hook: Callable[[], Awaitable[None]],
    ) -> dict[str, Any]:
        from app.mcp_server.tooling.orders_toss_variants import (
            _bind_toss_pre_send_hook,
            _toss_place_order_impl,
            toss_preview_order,
        )

        fields: dict[str, Any] = {
            "symbol": order.symbol,
            "side": order.side,
            "order_type": "limit",
            "quantity": str(quantity),
            "price": _plain(price),
            "market": "us",
            "time_in_force": "DAY",
        }
        preview = await toss_preview_order(**fields, rung=order.idempotency_key)
        approval_hash = preview.get("approval_hash")
        previewed = (preview.get("payload_preview") or {}).get("clientOrderId")
        if (
            preview.get("success") is not True
            or not isinstance(approval_hash, str)
            or preview.get("tick_adjusted")
            or previewed != client_order_id
        ):
            return {"success": False, "reason": "toss_preview_rejected"}
        with _bind_toss_pre_send_hook(hook):
            return await _toss_place_order_impl(
                **fields,
                dry_run=False,
                confirm=True,
                reason=STRATEGY_REASON,
                thesis=f"intent {order.intent_id}: strategy {order.strategy}",
                strategy=order.strategy,
                approval_hash=approval_hash,
                client_order_id_override=client_order_id,
            )

    async def cancel(
        self, order_id: str, *, hook: Callable[[], Awaitable[None]]
    ) -> dict[str, Any]:
        from app.mcp_server.tooling.orders_toss_variants import (
            _bind_toss_pre_send_hook,
            toss_cancel_order,
        )

        with _bind_toss_pre_send_hook(hook):
            return await toss_cancel_order(order_id, dry_run=False, confirm=True)

    async def orders_by_client_id(
        self, *, symbol: str, client_order_id: str, around: datetime
    ) -> list[Any]:
        from app.mcp_server.tooling.orders_toss_variants import _client_context

        day = around.astimezone(ET).date()
        found: dict[str, Any] = {}
        async with _client_context() as client:
            for status in ("OPEN", "CLOSED"):
                cursor: str | None = None
                for _ in range(20):
                    page = await client.list_orders(
                        status=status,
                        symbol=symbol,
                        from_date=day.isoformat(),
                        to_date=(day + timedelta(days=1)).isoformat(),
                        cursor=cursor,
                        limit=100,
                    )
                    for o in page.orders:
                        if o.client_order_id == client_order_id:
                            found[o.order_id] = o
                    if not page.has_next:
                        break
                    if not page.next_cursor or page.next_cursor == cursor:
                        raise RuntimeError("Toss order history cursor stalled")
                    cursor = page.next_cursor
                else:
                    raise RuntimeError("Toss order history exceeded its page cap")
        return list(found.values())

    async def ensure_ledger(self, record: ClaimRecord, order_id: str) -> bool:
        from sqlalchemy import select

        from app.mcp_server.tooling.kis_live_ledger import _order_session_factory
        from app.mcp_server.tooling.toss_live_ledger import record_toss_place_order
        from app.models.review import TossLiveOrderLedger

        async with _order_session_factory()() as db:
            existing = (
                await db.execute(
                    select(TossLiveOrderLedger.broker_order_id).where(
                        TossLiveOrderLedger.client_order_id == record.client_order_id
                    )
                )
            ).scalar_one_or_none()
        if existing is not None:
            return existing == order_id
        result = await record_toss_place_order(
            market="us",
            symbol=record.symbol,
            side=record.side,
            order_type="limit",
            time_in_force="DAY",
            quantity=Decimal(record.quantity or 0),
            price=record.limit_price,
            order_amount=None,
            currency="USD",
            client_order_id=record.client_order_id,
            broker_order_id=order_id,
            raw_response={
                "orderId": order_id,
                "clientOrderId": record.client_order_id,
                "evidence": "order_readback",
            },
            reason=STRATEGY_REASON,
            exit_reason=None,
            thesis=None,
            strategy=None,
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=f"E1 claim {record.idempotency_key}",
            indicators_snapshot=None,
            report_item_uuid=None,
            rung=None,
        )
        return result.get("ledger_id") is not None

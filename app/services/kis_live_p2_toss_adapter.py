"""Toss order path for the P2 NXT pilot (hk 7435).

The pilot's schedule, caps, journal and pre-send recheck are the KIS runner's.
Only the order mutations and their evidence move to Toss, so the pilot's orders
do not share the KIS order budget. Book, session and eligibility reads stay on
the KIS adapter: the KIS ``NX`` book is the only venue-specific NXT book.

Toss routes KR orders through its integrated (SOR) route and the order request
has no exchange field. Toss documents the KR ``preMarket`` session as "NXT
접속매매" and ``afterMarket`` as "KRX·NXT 애프터마켓의 합집합" (Open API
1.2.31, ``IntegratedHour``), so only ``nxt_pre`` is guaranteed to execute on
NXT; ``nxt_after`` is refused for Toss.
"""

import hashlib
import hmac
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from app.mcp_server.tooling.toss_approval import (
    build_canonical_payload,
    derive_client_order_id,
)
from app.services import kis_live_p2_adapter as kis
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST

TOSS_GATE = "KIS_LIVE_P2_NXT_TOSS_ENABLED"
STRATEGY = "kis_live_p2_nxt"
SAFE_ORDER_ID = re.compile(r"[A-Za-z0-9_\-]{1,64}")
# Statuses on which Toss answered the order request itself with a refusal.
# 408/409/429 and 5xx stay ambiguous.
_REFUSED_STATUSES = frozenset({400, 401, 403, 404, 422})

Side = Literal["buy", "sell"]


def gates_open() -> bool:
    return os.environ.get(GATE) == "true" and os.environ.get(TOSS_GATE) == "true"


def account_reference(settings: Any) -> str:
    """Stable HMAC of the Toss client identity and the pinned account sequence."""
    seq = getattr(settings, "toss_api_account_seq", None)
    client = getattr(settings, "toss_api_client_id", None) or getattr(
        settings, "toss_token_namespace_fp", None
    )
    if type(seq) is not int or not client:
        raise PermissionError(
            "P2 Toss requires TOSS_API_ACCOUNT_SEQ and a Toss client identity"
        )
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"kis_live_p2:toss:{client}:{seq}".encode(),
        hashlib.sha256,
    ).hexdigest()


def configured_account_reference() -> str:
    from app.core.config import settings

    return account_reference(settings)


def client_order_id(
    *,
    signal_id: str,
    symbol: str,
    side: Side,
    price: int,
    at: datetime,
    quantity: int = 1,
) -> str:
    """ROB-651 deterministic clientOrderId bound to the pilot signal."""
    canonical = build_canonical_payload(
        market="kr",
        symbol=symbol,
        side=side,
        order_type="limit",
        time_in_force="DAY",
        quantity=str(quantity),
        price=str(price),
        order_amount=None,
    )
    return derive_client_order_id(canonical, market="kr", now=at, rung=signal_id)


@dataclass(slots=True)
class _OnceHook:
    """Run the pilot claim exactly once, on the Toss account the send carries."""

    before_send: Callable[[], Awaitable[None]]
    account_seq: str
    attempts: int = 0

    async def __call__(self) -> None:
        from app.services.brokers.pre_send_account import PRE_SEND_ACCOUNT

        self.attempts += 1
        if self.attempts > 1 or not gates_open():
            raise PermissionError("P2 Toss mutation already attempted or disabled")
        if PRE_SEND_ACCOUNT.get() != self.account_seq:
            raise PermissionError("P2 Toss send carries another account")
        await self.before_send()
        if not gates_open():
            raise PermissionError("P2 Toss disabled before transport")


def _pinned_account_seq() -> str:
    from app.core.config import settings

    seq = getattr(settings, "toss_api_account_seq", None)
    if type(seq) is not int:
        raise PermissionError("P2 Toss requires TOSS_API_ACCOUNT_SEQ")
    return str(seq)


async def submit(
    *,
    signal_id: str,
    symbol: str,
    side: Side,
    account_ref: str,
    price: int,
    client_order_id: str,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
    quantity: int = 1,
) -> dict[str, Any]:
    """Preview, then place one whole-share limit order through the Toss tool."""
    from app.core.config import settings
    from app.mcp_server.tooling.orders_toss_variants import (
        _bind_toss_pre_send_hook,
        _toss_place_order_impl,
        toss_preview_order,
    )

    if confirm is not True or not gates_open():
        raise PermissionError("P2 Toss requires both live gates and confirmation")
    if account_ref != configured_account_reference():
        raise PermissionError("P2 Toss account reference changed")
    if getattr(settings, "toss_approval_hash_mode", "optional") == "off":
        raise PermissionError("P2 requires Toss order approval hashes")
    order: dict[str, Any] = {
        "symbol": symbol,
        "side": side,
        "order_type": "limit",
        "quantity": str(quantity),
        "price": str(price),
        "market": "kr",
        "time_in_force": "DAY",
    }
    preview = await toss_preview_order(**order, rung=signal_id)
    approval_hash = preview.get("approval_hash")
    previewed_id = (preview.get("payload_preview") or {}).get("clientOrderId")
    if preview.get("success") is not True or not isinstance(approval_hash, str):
        return {"success": False, "reason": "existing_toss_preview_rejected"}
    if preview.get("tick_adjusted") or previewed_id != client_order_id:
        return {"success": False, "reason": "toss_preview_differs_from_claim"}
    hook = _OnceHook(before_send, _pinned_account_seq())
    with _bind_toss_pre_send_hook(hook):
        result = await _toss_place_order_impl(
            **order,
            dry_run=False,
            confirm=True,
            reason="hk 7373 NXT execution measurement (hk 7435 Toss route)",
            thesis="Measure limit-order execution in the NXT premarket.",
            strategy=STRATEGY,
            approval_hash=approval_hash,
            client_order_id_override=client_order_id,
        )
    return classify_submit(result, hook_attempts=hook.attempts, cid=client_order_id)


def classify_submit(
    result: dict[str, Any], *, hook_attempts: int, cid: str
) -> dict[str, Any]:
    """Name the broker outcome; anything not proven stays ambiguous."""
    order_id = result.get("order_id")
    echoed = result.get("client_order_id")
    accepted = (
        hook_attempts == 1
        and result.get("mutation_sent") is True
        and isinstance(order_id, str)
        and SAFE_ORDER_ID.fullmatch(order_id) is not None
        and echoed in (None, cid)
    )
    # A second hook call means the client retried after a 429 or an OAuth
    # error. The first response's status is not carried here, so a retried send
    # stays ambiguous and recovery looks the order up by its clientOrderId.
    refused = (
        not accepted
        and hook_attempts == 1
        and order_id is None
        and result.get("status_code") in _REFUSED_STATUSES
    )
    return result | {
        "proven_not_created": refused,
        "confirmed_accepted": accepted,
        "client_order_id": cid,
    }


async def cancel(
    *,
    order_id: str,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    from app.mcp_server.tooling.orders_toss_variants import (
        _bind_toss_pre_send_hook,
        toss_cancel_order,
    )

    if confirm is not True or not gates_open():
        raise PermissionError("P2 Toss cancel requires both live gates")
    hook = _OnceHook(before_send, _pinned_account_seq())
    with _bind_toss_pre_send_hook(hook):
        return await toss_cancel_order(order_id, dry_run=False, confirm=True)


async def get_order(order_id: str) -> Any:
    from app.mcp_server.tooling.orders_toss_variants import _client_context

    async with _client_context() as client:
        return await client.get_order(order_id)


_MAX_ORDER_PAGES = 20


async def day_orders(symbol: str, claimed_at: datetime) -> list[Any]:
    """Every Toss order for the symbol on the claim's KST day, or raise."""
    from app.mcp_server.tooling.orders_toss_variants import _client_context

    day = claimed_at.astimezone(KST).date().isoformat()
    found: dict[str, Any] = {}
    async with _client_context() as client:

        async def read_all(status: str) -> None:
            cursor: str | None = None
            seen: set[str] = set()
            for _ in range(_MAX_ORDER_PAGES):
                page = await client.list_orders(
                    status=status,
                    symbol=symbol,
                    from_date=day,
                    to_date=day,
                    cursor=cursor,
                    limit=100,
                )
                for order in page.orders:
                    found[order.order_id] = order
                if not page.has_next:
                    return
                if not page.next_cursor or page.next_cursor in seen:
                    raise RuntimeError("Toss order history cursor stalled")
                seen.add(page.next_cursor)
                cursor = page.next_cursor
            raise RuntimeError("Toss order history exceeded its page cap")

        # OPEN first: an order moving to CLOSED meanwhile is still seen below.
        await read_all("OPEN")
        await read_all("CLOSED")
        return list(found.values())


async def recorded_fill_details(
    *,
    symbol: str,
    side: Side,
    order_no: str,
    claimed_at: datetime,
    fill_price: int,
    quantity: int = 1,
) -> dict[str, str]:
    """Broker-reported commission, tax and fill time from the order detail."""
    order = await get_order(order_no)
    execution = order.execution or {}
    if (
        order.order_id != order_no
        or order.symbol != symbol
        or str(order.side).upper() != side.upper()
        or str(order.status).upper() != "FILLED"
        or execution.get("averageFilledPrice") != Decimal(fill_price)
        or execution.get("filledQuantity") != Decimal(quantity)
    ):
        return {}
    return reported_costs(execution)


def reported_costs(execution: dict[str, Any]) -> dict[str, str]:
    details: dict[str, str] = {}
    for source, key in (("commission", "broker_fee"), ("tax", "broker_tax")):
        value = execution.get(source)
        if isinstance(value, Decimal) and value.is_finite() and value >= 0:
            details[key] = str(value)
    filled_at = execution.get("filledAt")
    if isinstance(filled_at, str) and filled_at:
        details["fill_time"] = filled_at
    return details


async def ensure_order_ledger(
    *,
    signal_id: str,
    symbol: str,
    side: Side,
    price: int,
    cid: str,
    order_id: str,
    quantity: int = 1,
) -> bool:
    """Record a readback-bound order accepted-only so toss_reconcile can book it."""
    from sqlalchemy import select

    from app.mcp_server.tooling.kis_live_ledger import _order_session_factory
    from app.mcp_server.tooling.toss_live_ledger import record_toss_place_order
    from app.models.review import TossLiveOrderLedger

    async with _order_session_factory()() as db:
        existing = (
            await db.execute(
                select(TossLiveOrderLedger.broker_order_id).where(
                    TossLiveOrderLedger.client_order_id == cid
                )
            )
        ).scalar_one_or_none()
    if existing is not None:
        return existing == order_id
    result = await record_toss_place_order(
        market="kr",
        symbol=symbol,
        side=side,
        order_type="limit",
        time_in_force="DAY",
        quantity=Decimal(quantity),
        price=Decimal(price),
        order_amount=None,
        currency="KRW",
        client_order_id=cid,
        broker_order_id=order_id,
        raw_response={
            "orderId": order_id,
            "clientOrderId": cid,
            "evidence": "order_readback",
        },
        reason="hk 7435 Toss NXT order readback",
        exit_reason=None,
        thesis=None,
        strategy=STRATEGY,
        target_price=None,
        stop_loss=None,
        min_hold_days=None,
        notes=f"P2 signal {signal_id}",
        indicators_snapshot=None,
        report_item_uuid=None,
        rung=None,
    )
    return result.get("ledger_id") is not None


async def notify_unresolved(
    signal_id: str, claim_time: datetime, observed_at: datetime
) -> bool:
    from app.monitoring.trade_notifier.notifier import get_trade_notifier

    text = (
        f"Toss NXT P2 unresolved 주문\nclaim={signal_id}\n"
        f"claim_at={claim_time.isoformat()}\nobserved_at={observed_at.isoformat()}"
    )
    return (
        await get_trade_notifier().notify_agent_message(
            text,
            parse_mode=None,
            correlation_id=signal_id,
            skip_discord=True,
            mirror_telegram=True,
        )
        is True
    )


# Book, session and eligibility reads are the KIS runner's, looked up per call.
async def active_session(now: datetime) -> str | None:
    return await kis.active_session(now)


async def nxt_eligible(symbol: str, now: datetime) -> bool:
    return await kis.nxt_eligible(symbol, now)


async def nxt_book(symbol: str) -> dict[str, Any]:
    return await kis.nxt_book(symbol)

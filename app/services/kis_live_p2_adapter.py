"""Production KIS adapters for the opt-in P2 runner."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from app.services.kis_live_p2_dispatch import (
    PilotDispatch,
    account_reference,
    pilot_dispatch,
)
from app.services.kis_live_p2_evidence import BrokerOrderIdentity, OrderClaim

Side = Literal["buy", "sell"]


async def submit(
    *,
    signal_id: str,
    symbol: str,
    side: Side,
    account_ref: str,
    price: int,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
    quantity: int = 1,
) -> dict[str, Any]:
    from app.core.config import settings
    from app.mcp_server.tooling.order_execution import _place_order_impl
    from app.mcp_server.tooling.orders_kis_variants import (
        _check_toss_warnings_for_kis_buy,
    )
    from app.services.brokers.kis.send_outcome import (
        OrderSendDisposition,
        OrderSendOutcomeTracker,
    )

    if not confirm:
        raise PermissionError("P2 submit requires explicit confirmation")
    if settings.order_approval_hash_mode == "off":
        raise PermissionError("P2 requires KIS order approval hashes")
    if side == "buy" and not (await _check_toss_warnings_for_kis_buy(symbol)).ok:
        return {"success": False, "reason": "kis_buy_warning"}
    order: dict[str, Any] = {
        "symbol": symbol,
        "market": "kr",
        "side": side,
        "order_type": "limit",
        "quantity": float(quantity),
        "price": float(price),
        "strategy": "kis_live_p2_nxt",
        "reason": "hk 7373 NXT execution measurement",
        "thesis": "Measure limit-order execution in the NXT extended session.",
        "client_order_id": signal_id,
        "correlation_id": signal_id,
    }
    preview = await _place_order_impl(**order, dry_run=True)
    approval_hash = preview.get("approval_hash")
    if preview.get("success") is not True or not isinstance(approval_hash, str):
        return _buy_ceiling(preview) or {
            "success": False,
            "reason": "existing_kis_preview_rejected",
        }
    tracker = OrderSendOutcomeTracker()
    with pilot_dispatch(
        PilotDispatch(
            symbol,
            side,
            price,
            before_send,
            account_ref=account_ref,
            quantity=quantity,
        ),
        confirm=confirm,
    ):
        try:
            result = await _place_order_impl(
                **order,
                dry_run=False,
                approval_hash=approval_hash,
                send_outcome=tracker,
            )
        except Exception:
            if not _proven_not_created(tracker, OrderSendDisposition.NOT_CREATED):
                raise
            result = {}
    return (_buy_ceiling(result) or result) | {
        "proven_not_created": _proven_not_created(
            tracker, OrderSendDisposition.NOT_CREATED
        ),
        "confirmed_accepted": tracker.disposition is OrderSendDisposition.ACCEPTED,
    }


def _buy_ceiling(result: dict[str, Any]) -> dict[str, Any] | None:
    error = result.get("error")
    if (
        isinstance(error, str)
        and error.startswith("Buy price ")
        and " exceeds current price " in error
    ):
        return {
            "success": False,
            "reason": "blocked_by_buy_ceiling",
            "ceiling_reference": error.rsplit(" ", 1)[-1],
        }
    return None


def _proven_not_created(tracker: Any, not_created: Any) -> bool:
    return (
        tracker.disposition is not_created
        and tracker.last_http_status is not None
        and 200 <= tracker.last_http_status < 500
    )


def configured_account_reference() -> str:
    from app.core.config import settings
    from app.services.brokers.kis.account_no import resolve_kis_account_parts

    return account_reference(settings, resolve_kis_account_parts(settings))


async def cancel(
    *,
    identity: BrokerOrderIdentity,
    symbol: str,
    side: Side,
    account_ref: str,
    price: int,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
    quantity: int = 1,
) -> dict[str, Any]:
    from app.services.brokers.kis import KISClient

    dispatch = PilotDispatch(
        symbol,
        side,
        price,
        before_send,
        identity.order_no,
        identity.branch_no,
        account_ref,
        quantity,
    )
    with pilot_dispatch(dispatch, confirm=confirm):
        return await KISClient().cancel_korea_order(
            order_number=identity.order_no,
            stock_code=symbol,
            quantity=quantity,
            price=price,
            order_type=side,
            krx_fwdg_ord_orgno=identity.branch_no,
        )


async def daily_orders(
    symbol: str, claimed_at: datetime, account_ref: str
) -> list[dict[str, Any]]:
    from app.services.brokers.kis import KISClient
    from app.services.kis_live_p2_evidence import KST

    day = claimed_at.astimezone(KST).strftime("%Y%m%d")
    return await KISClient().inquire_daily_order_domestic(
        start_date=day,
        end_date=day,
        stock_code=symbol,
        require_complete=True,
        p2_account_ref=account_ref,
    )


async def notify_unresolved(
    signal_id: str, claim_time: datetime, observed_at: datetime
) -> bool:
    from app.monitoring.trade_notifier.notifier import get_trade_notifier

    text = (
        f"KIS NXT P2 unresolved 주문\nclaim={signal_id}\n"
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


async def active_session(now: datetime) -> str | None:
    from app.services.brokers.toss.market_calendar import get_kr_nxt_session_from_toss

    return await get_kr_nxt_session_from_toss(now)


async def nxt_eligible(symbol: str, now: datetime) -> bool:
    from app.services.kr_symbol_universe_service import get_kr_nxt_tradability

    evidence = (await get_kr_nxt_tradability([symbol])).get(symbol)
    return (
        evidence is not None
        and evidence.nxt_tradable
        and not evidence.is_stale(now=now)
    )


async def nxt_book(symbol: str) -> dict[str, Any]:
    from app.services.brokers.kis import KISClient

    snapshot, extra = await KISClient().inquire_orderbook_snapshot(symbol, market="NX")
    return {
        "bid": snapshot.get("bidp1"),
        "ask": snapshot.get("askp1"),
        "bid_size": snapshot.get("bidp_rsqn1"),
        "ask_size": snapshot.get("askp_rsqn1"),
        "provider_time": snapshot.get("aspr_acpt_hour"),
        "last_trade": (extra or {}).get("stck_prpr"),
        "provider_date": snapshot.get("stck_bsop_date")
        or (extra or {}).get("stck_bsop_date"),
    }


async def recorded_fill_details(
    *,
    symbol: str,
    side: Side,
    order_no: str,
    claimed_at: datetime,
    fill_price: int,
    quantity: int = 1,
) -> dict[str, str]:
    from sqlalchemy import func, select

    from app.core.db import AsyncSessionLocal
    from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
    from app.models.trading import InstrumentType
    from app.services.kis_live_p2_evidence import KST

    local = claimed_at.astimezone(KST)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(
                select(ExecutionLedger).where(
                    ExecutionLedger.broker == "kis",
                    ExecutionLedger.account_mode == "live",
                    ExecutionLedger.instrument_type == InstrumentType.equity_kr,
                    ExecutionLedger.venue == "NXT",
                    ExecutionLedger.currency == "KRW",
                    ExecutionLedger.symbol == symbol,
                    ExecutionLedger.side == side,
                    func.ltrim(ExecutionLedger.broker_order_id, "0")
                    == order_no.lstrip("0"),
                    ExecutionLedger.filled_at >= start,
                    ExecutionLedger.filled_at < start + timedelta(days=1),
                    execution_ledger_in_effect(),
                )
            )
        ).all()
    if (
        len(rows) != 1
        or rows[0].filled_qty != quantity
        or rows[0].filled_price != fill_price
    ):
        return {}
    row = rows[0]
    details = {}
    if row.fee_basis == "broker_reported":
        if row.fee_amount is not None and row.fee_currency == "KRW":
            details["broker_fee"] = str(row.fee_amount)
        if row.tax_amount is not None:
            details["broker_tax"] = str(row.tax_amount)
    if row.filled_at_basis == "broker_fill_time":
        details["fill_time"] = row.filled_at.isoformat()
    return details


async def ensure_order_ledger(
    *,
    claim: OrderClaim,
    identity: BrokerOrderIdentity,
    order_time: str,
) -> bool:
    from app.mcp_server.tooling.kis_live_ledger import _save_kis_live_order_ledger

    if await owns_pilot_order(claim=claim, identity=identity, repair_branch=True):
        return True
    result = await _save_kis_live_order_ledger(
        symbol=claim.symbol,
        instrument_type="equity_kr",
        side=claim.side,
        order_type="limit",
        quantity=claim.quantity,
        price=claim.price,
        amount=claim.price * claim.quantity,
        currency="KRW",
        order_no=identity.order_no,
        order_time=order_time,
        krx_fwdg_ord_orgno=identity.branch_no,
        status="accepted",
        response_code=None,
        response_message=None,
        raw_response={"broker_exchange": "NXT", "evidence": "daily_order_readback"},
        reason="hk 7373 NXT daily order readback",
        thesis=None,
        strategy="kis_live_p2_nxt",
        target_price=None,
        stop_loss=None,
        min_hold_days=None,
        notes=None,
        exit_reason=None,
        indicators_snapshot=None,
        idempotency_key=claim.signal_id,
        trade_date=claim.sent_from,
    )
    return result is not None or await owns_pilot_order(
        claim=claim, identity=identity, repair_branch=True
    )


async def owns_pilot_order(
    *,
    claim: OrderClaim,
    identity: BrokerOrderIdentity,
    repair_branch: bool = False,
) -> bool:
    from app.mcp_server.tooling.kis_live_ledger import bind_pilot_ledger_identity

    return await bind_pilot_ledger_identity(
        signal_id=claim.signal_id,
        order_no=identity.order_no,
        branch_no=identity.branch_no,
        symbol=claim.symbol,
        side=claim.side,
        price=claim.price,
        claimed_at=claim.sent_from,
        repair_branch=repair_branch,
        quantity=claim.quantity,
    )

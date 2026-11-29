"""Production KIS adapters for the opt-in P2 runner."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from app.services.kis_live_p2_dispatch import PilotDispatch, pilot_dispatch
from app.services.kis_live_p2_evidence import BrokerOrderIdentity, OrderClaim

Side = Literal["buy", "sell"]


async def submit(
    *,
    signal_id: str,
    symbol: str,
    side: Side,
    price: int,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    from app.core.config import settings
    from app.mcp_server.tooling.order_execution import _place_order_impl
    from app.mcp_server.tooling.orders_kis_variants import (
        _check_toss_warnings_for_kis_buy,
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
        "quantity": 1.0,
        "price": float(price),
        "strategy": "kis_live_p2_nxt",
        "reason": "hk 7373 NXT execution measurement",
        "client_order_id": signal_id,
        "correlation_id": signal_id,
    }
    preview = await _place_order_impl(**order, dry_run=True)
    approval_hash = preview.get("approval_hash")
    if preview.get("success") is not True or not isinstance(approval_hash, str):
        return {"success": False, "reason": "existing_kis_preview_rejected"}
    with pilot_dispatch(
        PilotDispatch(symbol, side, price, before_send), confirm=confirm
    ):
        return await _place_order_impl(
            **order, dry_run=False, approval_hash=approval_hash
        )


async def cancel(
    *,
    identity: BrokerOrderIdentity,
    symbol: str,
    side: Side,
    price: int,
    confirm: bool,
    before_send: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    from app.services.brokers.kis import KISClient

    dispatch = PilotDispatch(
        symbol, side, price, before_send, identity.order_no, identity.branch_no
    )
    with pilot_dispatch(dispatch, confirm=confirm):
        return await KISClient().cancel_korea_order(
            order_number=identity.order_no,
            stock_code=symbol,
            quantity=1,
            price=price,
            order_type=side,
            krx_fwdg_ord_orgno=identity.branch_no,
        )


async def daily_orders(symbol: str, claimed_at: datetime) -> list[dict[str, Any]]:
    from app.services.brokers.kis import KISClient
    from app.services.kis_live_p2_evidence import KST

    local = claimed_at.astimezone(KST)
    # The existing KIS inquiry contract requires a two-date window for yesterday's rows.
    return await KISClient().inquire_daily_order_domestic(
        start_date=local.strftime("%Y%m%d"),
        end_date=(local + timedelta(days=1)).strftime("%Y%m%d"),
        stock_code=symbol,
        require_complete=True,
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
    if len(rows) != 1 or rows[0].filled_qty != 1 or rows[0].filled_price != fill_price:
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
    from sqlalchemy import select

    from app.mcp_server.tooling.kis_live_ledger import (
        _order_session_factory,
        _save_kis_live_order_ledger,
    )
    from app.models.review import KISLiveOrderLedger
    from app.services.kis_live_p2_evidence import KST

    async def bound() -> bool:
        async with _order_session_factory()() as db:
            row = await db.scalar(
                select(KISLiveOrderLedger).where(
                    KISLiveOrderLedger.order_no == identity.order_no
                )
            )
        return (
            row is not None
            and row.symbol == claim.symbol
            and row.side == claim.side
            and row.quantity == 1
            and row.price == claim.price
            and row.idempotency_key == claim.signal_id
            and row.krx_fwdg_ord_orgno == identity.branch_no
            and row.trade_date.astimezone(KST).date()
            == claim.sent_from.astimezone(KST).date()
        )

    if await bound():
        return True
    result = await _save_kis_live_order_ledger(
        symbol=claim.symbol,
        instrument_type="equity_kr",
        side=claim.side,
        order_type="limit",
        quantity=1,
        price=claim.price,
        amount=claim.price,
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
        idempotency_key=claim.signal_id,
        trade_date=claim.sent_from,
    )
    return result is not None or await bound()

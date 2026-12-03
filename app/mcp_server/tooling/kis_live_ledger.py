"""ROB-395 — KIS live order ledger writes + reconciliation.

SEND records accepted/rejected only (no trades/journal/realized_pnl). RECONCILE
applies journal mutations from order-id-keyed broker fill evidence. Fully
isolated from the mock ledger (kis_live_order_ledger vs kis_mock_order_ledger).
"""

from __future__ import annotations

import datetime
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from typing import cast as typing_cast

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.core.timezone import KST, now_kst
from app.mcp_server.tooling.order_journal import (
    _close_journals_on_sell,
    _create_trade_journal_for_buy,
    _link_journal_to_fill,
    _save_order_fill,
)
from app.mcp_server.tooling.proposal_rung_convergence import (
    candidate_scan_coverage,
    run_resting_rung_sweep,
    scanned_row_bounds,
)
from app.mcp_server.tooling.shared import logger
from app.mcp_server.tooling.shared import to_float as _to_float
from app.models.review import KISLiveOrderLedger
from app.services.brokers.kis.live_order_expiry import (
    SESSION_REGULAR,
    classify_day_order_expiry,
    classify_kr_accept_session,
    kr_day_order_expiry,
    nxt_session_closed,
)
from app.services.brokers.kis.mock_scalping_exec.fill_evidence import (
    FillVerdict,
    classify_fill_evidence,
)
from app.services.brokers.kis.reconcile_origin import (
    manual_review_expression,
    obvious_manual_review,
    requires_manual_review,
    rung_has_manual_kis_evidence,
)
from app.services.kis_live_order_ledger_service import KISLiveOrderLedgerService
from app.services.live_correlation import live_correlation_id
from app.services.live_place_provenance import publish_place_time_forecast

# lifecycle_state mirrors status for live (no separate mock shadow semantics)
_STATUS_TO_LIFECYCLE: dict[str, str] = {
    "accepted": "accepted",
    "rejected": "failed",
    "unknown": "anomaly",
    "filled": "filled",
    "partial": "partial",
    "pending": "accepted",
    "cancelled": "cancelled",
    "expired": "cancelled",  # ROB-476 — terminal, no journal side-effect
    "anomaly": "anomaly",
}


def _status_to_lifecycle(status: str) -> str:
    return _STATUS_TO_LIFECYCLE.get(status, "anomaly")


def _derive_live_send_status(*, rt_cd: str | None, order_no: str | None) -> str:
    """Derive accepted|rejected|unknown from broker submit response.

    Never fakes success: a non-zero rt_cd is broker evidence of rejection.
    """
    if rt_cd == "0":
        return "accepted"
    if rt_cd and rt_cd != "0":
        return "rejected"
    return "accepted" if order_no else "unknown"


def _order_session_factory() -> async_sessionmaker[AsyncSession]:
    return typing_cast(
        async_sessionmaker[AsyncSession], typing_cast(object, AsyncSessionLocal)
    )


def _to_decimal(val: Any) -> Decimal | None:
    if val in ("", None):
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, TypeError, ValueError):
        return None


async def _save_kis_live_order_ledger(
    *,
    symbol: str,
    instrument_type: str,
    side: str,
    order_type: str,
    quantity: float,
    price: float,
    amount: float,
    currency: str,
    order_no: str | None,
    order_time: str | None,
    krx_fwdg_ord_orgno: str | None,
    status: str,
    response_code: str | None,
    response_message: str | None,
    raw_response: dict[str, Any] | None,
    reason: str | None,
    thesis: str | None,
    strategy: str | None,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    exit_reason: str | None,
    exit_intent: str | None = None,
    indicators_snapshot: dict[str, Any] | None,
    fee: float = 0.0,
    report_item_uuid: uuid.UUID | None = None,
    approval_hash: str | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    trade_date: datetime.datetime | None = None,
) -> int | None:
    """Insert one accepted/rejected live order row. Returns new id or None."""
    try:
        async with _order_session_factory()() as db:
            stmt = (
                pg_insert(KISLiveOrderLedger)
                .values(
                    trade_date=trade_date or now_kst(),
                    symbol=symbol,
                    instrument_type=instrument_type,
                    side=side,
                    order_type=order_type,
                    quantity=quantity,
                    price=price,
                    amount=amount,
                    fee=fee,
                    currency=currency,
                    order_no=order_no,
                    order_time=order_time,
                    krx_fwdg_ord_orgno=krx_fwdg_ord_orgno,
                    account_mode="kis_live",
                    broker="kis",
                    status=status,
                    lifecycle_state=_status_to_lifecycle(status),
                    response_code=response_code,
                    response_message=response_message,
                    raw_response=raw_response,
                    reason=(reason or None),
                    thesis=thesis,
                    strategy=strategy,
                    target_price=_to_decimal(target_price),
                    stop_loss=_to_decimal(stop_loss),
                    min_hold_days=min_hold_days,
                    notes=notes,
                    exit_reason=exit_reason,
                    exit_intent=exit_intent,
                    indicators_snapshot=indicators_snapshot,
                    report_item_uuid=report_item_uuid,
                    approval_hash=approval_hash,
                    idempotency_key=idempotency_key,
                    correlation_id=correlation_id,
                )
                .on_conflict_do_nothing(constraint="uq_kis_live_ledger_order_no")
            )
            result = await db.execute(stmt)
            await db.commit()
            if result.inserted_primary_key and result.inserted_primary_key[0]:
                return typing_cast(int, result.inserted_primary_key[0])
            return None
    except Exception as exc:
        logger.warning("Failed to save kis_live order ledger row: %s", exc)
        return None


_BROKER_EXCHANGE_KEYS = ("EXCG_ID_DVSN_CD", "excg_id_dvsn_cd", "exg_id_dvsn_cd")


def _expected_day_order_expiry(
    now: datetime.datetime,
    *,
    side: str,
    accept_session: str | None = None,
    unsettled_regular_buy_downgrade: bool = False,
) -> tuple[str | None, str]:
    """(ISO expiry, categorical reason) for a KR day order by accept-session × side.

    ROB-671: delegates to the stdlib-only classifier. Regular-session BUY stays
    20:00 KST by conservative default (the historical 15:30 death may be a D+2
    unsettled-cash cancel, not session expiry); the downgrade is gated by
    ``settings.kis_regular_buy_unsettled_expiry_1530``. Regular SELL / premarket /
    nxt_after carry to the NXT close (20:00).
    """
    try:
        return kr_day_order_expiry(
            accepted_at=now.astimezone(KST),
            side=side,
            accept_session=accept_session,
            unsettled_regular_buy_downgrade=unsettled_regular_buy_downgrade,
        )
    except (ValueError, OverflowError):
        return None, "unknown_session"


def _build_kr_routing_note(*, side: str, accept_session: str) -> str:
    """Dynamic SOR routing note that warns about session × side death risk."""
    base = "SOR auto-route (KRX; NXT-eligible)"
    normalized_side = (side or "").strip().lower()
    if accept_session == SESSION_REGULAR and normalized_side == "buy":
        return (
            f"{base}. 정규장 매수: 미수/미결제(현금 미결제) 자금이면 15:30 소멸 위험 — "
            "체결/생존 여부는 remaining_qty(잔량)로 확인하세요."
        )
    if normalized_side == "sell":
        return f"{base}. NXT carry: SOR 현금매도는 NXT 마감(20:00 KST)까지 유효합니다."
    return f"{base}. NXT-eligible: 20:00 KST까지 유효합니다."


def _extract_broker_exchange(execution_result: dict[str, Any]) -> str | None:
    """Read the broker-reported exchange factually; None if absent (no fabrication)."""
    output = execution_result.get("output") or {}
    for source in (execution_result, output):
        for key in _BROKER_EXCHANGE_KEYS:
            val = source.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    return None


async def _record_kis_live_order(
    *,
    normalized_symbol: str,
    market_type: str,
    side: str,
    order_type: str,
    dry_run_result: dict[str, Any],
    execution_result: dict[str, Any],
    reason: str | None,
    exit_reason: str | None,
    exit_intent: str | None = None,
    thesis: str | None,
    strategy: str | None,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    indicators_snapshot: dict[str, Any] | None,
    report_item_uuid: uuid.UUID | None = None,
    approval_hash: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Record a live KR order as accepted/rejected. No fill/journal/pnl booked."""
    now = now_kst()
    accept_session = classify_kr_accept_session(now)
    expiry_iso, expiry_reason = _expected_day_order_expiry(
        now,
        side=side,
        accept_session=accept_session,
        unsettled_regular_buy_downgrade=settings.kis_regular_buy_unsettled_expiry_1530,
    )

    price_val = _to_float(dry_run_result.get("price"), default=0.0)

    qty_val = _to_float(dry_run_result.get("quantity"), default=0.0)
    amt_val = _to_float(dry_run_result.get("estimated_value"), default=0.0)
    currency = "KRW" if market_type != "equity_us" else "USD"

    order_no = execution_result.get("odno") or execution_result.get("ord_no")
    order_time = execution_result.get("ord_tmd")
    raw_output = execution_result.get("output") or {}
    krx_orgno = execution_result.get("krx_fwdg_ord_orgno") or raw_output.get(
        "KRX_FWDG_ORD_ORGNO"
    )
    rt_cd = str(execution_result.get("rt_cd", "")) or None
    msg = execution_result.get("msg") or execution_result.get("msg1")

    status = _derive_live_send_status(
        rt_cd=rt_cd, order_no=str(order_no) if order_no else None
    )

    correlation_id = live_correlation_id(
        account_scope="kis_live",
        symbol=normalized_symbol,
        side=side,
        price=Decimal(str(price_val)),
        quantity=Decimal(str(qty_val)),
        kst_trade_day=now.strftime("%Y-%m-%d"),
        rung=0,
    )
    ledger_id = await _save_kis_live_order_ledger(
        symbol=normalized_symbol,
        instrument_type=market_type,
        side=side,
        order_type=order_type,
        quantity=qty_val,
        price=price_val,
        amount=amt_val,
        currency=currency,
        order_no=str(order_no) if order_no else None,
        order_time=order_time,
        krx_fwdg_ord_orgno=krx_orgno,
        status=status,
        response_code=rt_cd,
        response_message=msg,
        raw_response=execution_result,
        reason=reason,
        thesis=thesis,
        strategy=strategy,
        target_price=target_price,
        stop_loss=stop_loss,
        min_hold_days=min_hold_days,
        notes=notes,
        exit_reason=exit_reason,
        exit_intent=exit_intent,
        indicators_snapshot=indicators_snapshot,
        report_item_uuid=report_item_uuid,
        approval_hash=approval_hash,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
    )

    if status == "accepted":
        await publish_place_time_forecast(
            correlation_id=correlation_id,
            symbol=normalized_symbol,
            instrument_type=market_type,
            side=side,
            target_price=target_price,
            min_hold_days=min_hold_days,
            session_label="kis_live_place",
            created_by="auto_place_live",
            report_item_uuid=str(report_item_uuid) if report_item_uuid else None,
        )

    return {
        "success": True,
        "dry_run": False,
        "preview": dry_run_result,
        "execution": execution_result,
        "account_mode": "kis_live",
        "broker": "kis",
        "ledger_id": ledger_id,
        "order_id": str(order_no) if order_no else None,
        "odno": str(order_no) if order_no else None,
        "order_time": order_time,
        "krx_fwdg_ord_orgno": krx_orgno,
        "broker_status": status,
        "response_code": rt_cd,
        "response_message": msg,
        "fill_recorded": False,
        "journal_created": False,
        "order_validity": "day",
        "routing": {
            "requested_venue": "auto",
            "note": _build_kr_routing_note(side=side, accept_session=accept_session),
        },
        "expected_expiry": expiry_iso,
        "expiry_reason": expiry_reason,
        "broker_exchange": _extract_broker_exchange(execution_result),
        "correlation_id": correlation_id,
        "message": (
            "KIS live order accepted (pending fill); run kis_live_reconcile_orders "
            "to record fill/journal once the broker confirms execution"
            if status == "accepted"
            else f"KIS live order not accepted (broker_status={status})"
        ),
    }


def _create_live_kis_client() -> Any:
    from app.services.brokers.kis import KISClient

    return KISClient()


_KST = datetime.timezone(datetime.timedelta(hours=9))

# KIS inquire-daily-ccld supports up to ~3 months; anchor the window on the
# order's trade_date so older stuck rows can still recover their evidence.
_LIVE_DAILY_ORDER_LOOKBACK_DAYS = 90


def _today_yyyymmdd() -> str:
    return datetime.datetime.now(_KST).strftime("%Y%m%d")


def _coerce_order_date(
    value: datetime.datetime | datetime.date | str | None,
) -> datetime.date | None:
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            return value.astimezone(_KST).date()
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) >= 8 and text[:8].isdigit():
            try:
                return datetime.datetime.strptime(text[:8], "%Y%m%d").date()
            except ValueError:
                return None
        try:
            return datetime.date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _live_daily_order_window(
    order_trade_date: datetime.datetime | datetime.date | str | None,
) -> tuple[str, str]:
    today = datetime.datetime.strptime(_today_yyyymmdd(), "%Y%m%d").date()
    earliest = today - datetime.timedelta(days=_LIVE_DAILY_ORDER_LOOKBACK_DAYS - 1)
    order_date = _coerce_order_date(order_trade_date)
    if order_date is None:
        return earliest.strftime("%Y%m%d"), today.strftime("%Y%m%d")

    # ROB-487 follow-up: live TTTC8001R accepted exact order-date probes for
    # prior-day rows, while a broad order_date..today range can fail with
    # KIER2570 "조회일자를 확인하십시오". For known ledger rows, reconcile the
    # broker evidence on the single order date; keep the 90-day cap/future clamp
    # as a fail-closed boundary for stale or malformed rows.
    start = max(order_date, earliest)
    if start > today:
        start = today
    return start.strftime("%Y%m%d"), start.strftime("%Y%m%d")


def _order_date_kst(row: Any) -> datetime.date | None:
    """Ledger row's order date in KST (created_at first, trade_date fallback).

    Naive timestamps are assumed KST (app/core/timezone convention). Returns
    None when underivable — callers must then refuse terminal markings
    (fail-closed) because the evidence window cannot be proven to cover the
    order date.
    """
    date_fields = (
        ("trade_date", "created_at")
        if getattr(row, "strategy", None) == "kis_live_p2_nxt"
        else ("created_at", "trade_date")
    )
    for attr in date_fields:
        dt = getattr(row, attr, None)
        if isinstance(dt, datetime.datetime):
            if dt.tzinfo is None:
                return dt.date()
            return dt.astimezone(KST).date()
    return None


async def _fetch_live_daily_rows(
    *,
    symbol: str,
    order_no: str | None,
    order_trade_date: datetime.datetime | datetime.date | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch live daily-execution rows for a KR order (is_mock=False).

    ROB-487: TTTC8001R is ORDER-DATE-windowed — a today-only window returns
    zero rows for prior-day orders (live-verified 2026-06-10: the 20260610
    window contained none of the 6/9 orders). Callers must pass the ledger
    row's order date as ``order_trade_date`` so next-day reconciles can still
    see prior-day fills. Follow-up live smoke showed that a broad
    order_date..today range can fail with KIER2570; known ledger rows therefore
    query the exact order date (start_date == end_date == order_date), bounded
    by the 90-day cap in ``_live_daily_order_window``.
    """
    kis = _create_live_kis_client()
    start_date, end_date = _live_daily_order_window(order_trade_date)
    rows = await kis.inquire_daily_order_domestic(
        start_date=start_date,
        end_date=end_date,
        stock_code=symbol,
        order_number=order_no or "",
        is_mock=False,
    )
    return rows or []


async def _update_ledger_outcome(
    *,
    ledger_id: int,
    status: str,
    filled_qty: Decimal | None = None,
    avg_fill_price: Decimal | None = None,
    trade_id: int | None = None,
    journal_id: int | None = None,
) -> None:
    """Update a ledger row's reconcile outcome (status + fill + linkage)."""
    try:
        async with _order_session_factory()() as db:
            values: dict[str, Any] = {
                "status": status,
                "lifecycle_state": _status_to_lifecycle(status),
                "reconciled_at": now_kst(),
            }
            if filled_qty is not None:
                values["filled_qty"] = filled_qty
            if avg_fill_price is not None:
                values["avg_fill_price"] = avg_fill_price
            if trade_id is not None:
                values["trade_id"] = trade_id
            if journal_id is not None:
                values["journal_id"] = journal_id
            await db.execute(
                update(KISLiveOrderLedger)
                .where(KISLiveOrderLedger.id == ledger_id)
                .values(**values)
            )
            await db.commit()
    except Exception as exc:
        logger.warning(
            "Failed to update kis_live ledger outcome id=%s: %s", ledger_id, exc
        )


async def _mark_ledger_cancelled(order_no: str | None) -> int:
    """Mark a non-terminal live ledger row as cancelled (proactive on cancel).

    Idempotent: only touches accepted/pending/partial rows for ``order_no`` so a
    later reconcile cannot reopen it. Returns the number of rows updated.
    """
    if not order_no:
        return 0
    try:
        async with _order_session_factory()() as db:
            statement = update(KISLiveOrderLedger).where(
                KISLiveOrderLedger.order_no == order_no,
                KISLiveOrderLedger.status.in_(("accepted", "pending", "partial")),
            )
            result = await db.execute(
                statement.values(
                    status="cancelled",
                    lifecycle_state=_status_to_lifecycle("cancelled"),
                    reconciled_at=now_kst(),
                )
            )
            await db.commit()
            return result.rowcount or 0
    except Exception as exc:
        logger.warning(
            "Failed to mark kis_live ledger cancelled order_no=%s: %s", order_no, exc
        )
        return 0


async def _repoint_ledger_after_modify(
    *,
    old_order_no: str | None,
    new_order_no: str | None,
    new_price: float | None = None,
    new_quantity: float | None = None,
) -> int:
    """Re-point a live ledger row to a modified order's new order_no.

    KIS 정정주문 issues a fresh odno, so keep the captured intent attached to the
    live order — otherwise reconcile would mark the old order cancelled and lose
    track of the replacement. Updates price/quantity only when supplied. Returns
    the number of rows updated.
    """
    if not old_order_no or not new_order_no:
        return 0
    values: dict[str, Any] = {"order_no": new_order_no}
    if new_price is not None:
        values["price"] = new_price
    if new_quantity is not None:
        values["quantity"] = new_quantity
    try:
        async with _order_session_factory()() as db:
            result = await db.execute(
                update(KISLiveOrderLedger)
                .where(
                    KISLiveOrderLedger.order_no == old_order_no,
                    KISLiveOrderLedger.status.in_(("accepted", "pending", "partial")),
                )
                .values(**values)
            )
            await db.commit()
            return result.rowcount or 0
    except Exception as exc:
        logger.warning(
            "Failed to repoint kis_live ledger %s->%s: %s",
            old_order_no,
            new_order_no,
            exc,
        )
        return 0


async def _load_ledger_row(ledger_id: int) -> KISLiveOrderLedger:
    async with _order_session_factory()() as db:
        row = (
            await db.execute(
                select(KISLiveOrderLedger).where(KISLiveOrderLedger.id == ledger_id)
            )
        ).scalar_one()
        db.expunge(row)
        return row


# ROB-719 gap D — documented scan order for the open-row candidate scan:
# evidence-reachable rows first (a probeable order_no whose KST order date is
# still inside the TTTC8001R lookback), beyond-reach rows only in leftover
# slots, created_at ASC + id ASC inside each tier.  The previous plain
# created_at ASC let permanently unresolvable oldest rows occupy every limit
# slot on every pass, so newer resolvable rows were never scanned.
_KR_OPEN_SCAN_ORDER = (
    "evidence-reachable first (order_no present, KST order date inside the "
    "90-day TTTC8001R lookback), then created_at ASC, id ASC; beyond-reach "
    "rows fill only leftover slots"
)
_KR_OPEN_SCAN_ORDER_WITH_HELD = (
    "automatic candidates first, then "
    + _KR_OPEN_SCAN_ORDER
    + "; manual-review rows fill only leftover slots"
)


def _kr_evidence_reach_cutoff() -> datetime.datetime:
    """``created_at`` lower bound for rows still probeable by TTTC8001R.

    ``_live_daily_order_window`` probes the exact order date and clamps at
    ``_LIVE_DAILY_ORDER_LOOKBACK_DAYS`` back; a row whose order date is older
    than the earliest probeable date queries a wrong (clamped) date and can
    never return evidence.  Order date is the row's KST ``created_at`` date
    (``_order_date_kst``), so reachability is a ``created_at`` cutoff.
    """
    today = datetime.datetime.now(_KST).date()
    earliest = today - datetime.timedelta(days=_LIVE_DAILY_ORDER_LOOKBACK_DAYS - 1)
    return datetime.datetime.combine(earliest, datetime.time.min, tzinfo=_KST)


def _kr_beyond_reach_clause() -> Any:
    """Open rows that can never produce broker evidence this scan.

    A missing/blank ``order_no`` makes ``classify_fill_evidence`` return NONE
    forever, and an order date older than the TTTC8001R lookback falls outside
    the probeable window.  Both are permanently unresolvable — they must not
    occupy limit slots ahead of reachable rows.
    """
    return or_(
        KISLiveOrderLedger.order_no.is_(None),
        func.trim(KISLiveOrderLedger.order_no) == "",
        case(
            (
                KISLiveOrderLedger.strategy == "kis_live_p2_nxt",
                KISLiveOrderLedger.trade_date,
            ),
            else_=KISLiveOrderLedger.created_at,
        )
        < _kr_evidence_reach_cutoff(),
    )


async def _list_open_ledger_rows(
    *, symbol: str | None, order_no: str | None, limit: int
) -> list[KISLiveOrderLedger]:
    """Non-terminal live ledger rows (accepted/pending) needing reconcile.

    Scan order is the aged ``_KR_OPEN_SCAN_ORDER`` — rows beyond the broker
    evidence reach are deprioritized instead of being allowed to starve the
    scan (ROB-719 gap D).
    """
    async with _order_session_factory()() as db:
        held = manual_review_expression().label("manual_review")
        stmt = select(KISLiveOrderLedger, held).where(
            KISLiveOrderLedger.status.in_(("accepted", "pending", "partial"))
        )
        if symbol:
            stmt = stmt.where(KISLiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(KISLiveOrderLedger.order_no == order_no)
        stmt = stmt.order_by(
            manual_review_expression().asc(),
            _kr_beyond_reach_clause().asc(),
            KISLiveOrderLedger.created_at.asc(),
            KISLiveOrderLedger.id.asc(),
        ).limit(limit)
        pairs = list((await db.execute(stmt)).all())
        rows = []
        for row, manual_review in pairs:
            row._auto_reconcile_held = bool(manual_review)
            db.expunge(row)
            rows.append(row)
        return rows


async def _count_open_ledger_rows(*, symbol: str | None, order_no: str | None) -> int:
    """Total open rows, ignoring the scan limit (ROB-1284 AC3 truncation proof)."""
    async with _order_session_factory()() as db:
        stmt = (
            select(func.count())
            .select_from(KISLiveOrderLedger)
            .where(KISLiveOrderLedger.status.in_(("accepted", "pending", "partial")))
        )
        if symbol:
            stmt = stmt.where(KISLiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(KISLiveOrderLedger.order_no == order_no)
        return int((await db.execute(stmt)).scalar_one())


async def _count_beyond_reach_ledger_rows(
    *, symbol: str | None, order_no: str | None
) -> int:
    """Open rows beyond broker evidence reach (ROB-719 gap D reporting)."""
    async with _order_session_factory()() as db:
        stmt = (
            select(func.count())
            .select_from(KISLiveOrderLedger)
            .where(KISLiveOrderLedger.status.in_(("accepted", "pending", "partial")))
            .where(_kr_beyond_reach_clause())
            .where(~manual_review_expression())
        )
        if symbol:
            stmt = stmt.where(KISLiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(KISLiveOrderLedger.order_no == order_no)
        return int((await db.execute(stmt)).scalar_one())


async def _count_manual_review_ledger_rows(
    *, symbol: str | None, order_no: str | None
) -> tuple[int, int]:
    async with _order_session_factory()() as db:
        stmt = (
            select(
                func.count(),
                func.count().filter(
                    KISLiveOrderLedger.status.in_(("accepted", "pending", "partial"))
                ),
            )
            .select_from(KISLiveOrderLedger)
            .where(
                KISLiveOrderLedger.status.in_(
                    (
                        "accepted",
                        "pending",
                        "partial",
                        "filled",
                        "cancelled",
                        "expired",
                        "rejected",
                    )
                )
            )
            .where(manual_review_expression())
        )
        if symbol:
            stmt = stmt.where(KISLiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(KISLiveOrderLedger.order_no == order_no)
        total, open_count = (await db.execute(stmt)).one()
        return int(total), int(open_count)


async def _ledger_requires_manual_review(row: KISLiveOrderLedger) -> bool:
    if obvious_manual_review(row):
        return True
    try:
        async with _order_session_factory()() as db:
            return await requires_manual_review(db, row)
    except Exception as exc:  # noqa: BLE001 - unknown origin must not book
        logger.error(
            "KIS reconcile origin unavailable: error_class=%s", type(exc).__name__
        )
        return True


async def _converge_kis_proposal_rung(
    row: KISLiveOrderLedger,
    *,
    ledger_status: str,
    filled_qty: Decimal | None,
) -> dict[str, Any] | None:
    """Project broker-verified KIS terminal evidence in an independent session.

    Runs on broker evidence even if the ledger outcome write above was
    swallowed — the rung projection is idempotent, so a later rerun repairs
    the ledger row without double-converging.
    """
    from app.models.order_proposals import OrderProposalRung
    from app.services.order_proposals import OrderProposalsService

    terminal_state = {
        "filled": "filled",
        "cancelled": "cancelled",
        "expired": "expired",
        # A broker rejection observed after submission is expiry evidence for a
        # resting DAY rung; do not force the submit-time `rejected` transition.
        "rejected": "expired",
    }.get(ledger_status)
    if terminal_state is None:
        return None
    try:
        async with _order_session_factory()() as db:
            service = OrderProposalsService(db)
            rung_id = await service.find_unambiguous_evidence_rung_id(
                correlation_id=row.correlation_id,
                broker_order_id=row.order_no,
                idempotency_key=row.idempotency_key,
                account_mode="kis_live",
                symbol=row.symbol,
                market=row.instrument_type,
            )
            if rung_id is None:
                return None
            if await rung_has_manual_kis_evidence(db, rung_id):
                return {
                    "converged": False,
                    "requires_manual_review": True,
                    "reason": "e1_or_unproven_order_origin",
                }
            # A broker-confirmed cancel or DAY-expiry sweep may carry a final
            # booked partial fill (e.g. _mark_ledger_cancelled preserves
            # filled_qty).  Project that quantity onto the SAME validated rung
            # — record_fill_evidence re-picks a rung by broker id without a
            # symbol/market scope, which can attribute the partial to an
            # unrelated rung sharing the order number.  The terminal close then
            # carries close_filled_qty (None unless the rung was already
            # partially_filled) so the service preserves the larger booked qty.
            close_filled_qty: Decimal | None = None
            if (
                ledger_status in {"cancelled", "expired"}
                and filled_qty
                and filled_qty > 0
            ):
                current = (
                    await db.execute(
                        select(
                            OrderProposalRung.state, OrderProposalRung.filled_qty
                        ).where(OrderProposalRung.id == rung_id)
                    )
                ).one_or_none()
                if current is not None and current.state == "partially_filled":
                    # The rung already holds a booked partial — a
                    # partially_filled self-transition is illegal, so the
                    # terminal close carries the larger booked qty instead.
                    close_filled_qty = max(
                        filled_qty, current.filled_qty or Decimal("0")
                    )
                else:
                    await service.record_fill_evidence_for_rung(
                        rung_id=rung_id,
                        correlation_id=row.correlation_id,
                        broker_order_id=row.order_no,
                        idempotency_key=row.idempotency_key,
                        filled_qty=filled_qty,
                        terminal_state="partially_filled",
                        now=datetime.datetime.now(datetime.UTC),
                        account_mode="kis_live",
                        symbol=row.symbol,
                        market=row.instrument_type,
                    )
            rung = await service.record_fill_evidence_for_rung(
                rung_id=rung_id,
                correlation_id=row.correlation_id,
                broker_order_id=row.order_no,
                idempotency_key=row.idempotency_key,
                filled_qty=(
                    close_filled_qty
                    if terminal_state in {"cancelled", "expired"}
                    else filled_qty
                ),
                terminal_state=terminal_state,
                now=datetime.datetime.now(datetime.UTC),
                account_mode="kis_live",
                symbol=row.symbol,
                market=row.instrument_type,
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - ledger booking remains authoritative
        logger.error(
            "KIS proposal rung convergence failed ledger_id=%s order_no=%s "
            "ledger_status=%s: %s",
            row.id,
            row.order_no,
            ledger_status,
            exc,
        )
        return {"converged": False, "error": str(exc) or exc.__class__.__name__}
    if rung is None:
        return None
    return {"converged": True, "proposal_rung_state": rung.state}


async def _repair_terminal_kis_proposal_projections(
    *, symbol: str | None, order_id: str | None, limit: int
) -> dict[str, int]:
    """Idempotently repair KIS terminal ledger rows skipped by the open scan."""
    async with _order_session_factory()() as db:
        rows, anomalies, scan = await KISLiveOrderLedgerService(
            db
        ).list_terminal_projection_candidates(
            symbol=symbol, order_id=order_id, limit=limit
        )
    report = {
        "candidates": len(rows),
        "converged": 0,
        "failed": 0,
        "anomalies": anomalies,
        "scan": scan,
    }
    for row in rows:
        result = await _converge_kis_proposal_rung(
            row, ledger_status=row.status, filled_qty=row.filled_qty
        )
        if result is not None and result.get("converged") is False:
            report["failed"] += 1
        else:
            report["converged"] += 1
    return report


async def _reconcile_one_ledger_row(
    row: KISLiveOrderLedger,
    *,
    dry_run: bool,
    scope: Literal["full", "terminal_only"] = "full",
) -> dict[str, Any]:
    """Classify one accepted/pending order and apply journal mutation if filled.

    Pending -> noop, or expired/cancelled on broker evidence after NXT close
    (20:00 KST). NONE verdict -> fail-closed noop_no_evidence with
    requires_manual_review (missing evidence is never cancellation evidence).
    Filled/partial -> delta-idempotent booking from BROKER-confirmed qty/price.
    """
    order_no = row.order_no
    if await _ledger_requires_manual_review(row):
        return {
            "ledger_id": row.id,
            "order_id": order_no,
            "symbol": row.symbol,
            "side": row.side,
            "verdict": "manual_review",
            "action": "requires_manual_review",
            "requires_manual_review": True,
            "reason": "requires_manual_review",
            "reason_code": "e1_or_unproven_order_origin",
        }
    order_date = _order_date_kst(row)
    rows = await _fetch_live_daily_rows(
        symbol=row.symbol,
        order_no=order_no,
        order_trade_date=order_date or getattr(row, "trade_date", None),
    )
    evidence = classify_fill_evidence(order_no=order_no, rows=rows)

    base = {
        "ledger_id": row.id,
        "order_id": order_no,
        "symbol": row.symbol,
        "side": row.side,
        "verdict": str(evidence.verdict),
        "filled_qty": float(evidence.filled_qty)
        if evidence.filled_qty is not None
        else None,
        "avg_price": float(evidence.avg_price)
        if evidence.avg_price is not None
        else None,
    }

    if evidence.verdict == FillVerdict.PENDING:
        # ROB-487: SOR day order는 NXT 마감(20:00 KST)까지 살아있다. KRX 전용
        # 주문도 20:00까지 보수적으로 대기 — evidence-first booking이라 늦은
        # terminal 마킹은 무해하고, 조기 마킹(6/9 19:02 사례)은 유해하다.
        nxt_closed = order_date is not None and nxt_session_closed(
            order_date=order_date, now=now_kst()
        )
        expiry = classify_day_order_expiry(
            rows=rows, order_no=order_no, nxt_closed=nxt_closed
        )
        if expiry in ("expired", "cancelled"):
            base["verdict"] = expiry
            base["action"] = (
                f"marked_{expiry}" if not dry_run else f"would_mark_{expiry}"
            )
            if not dry_run:
                await _update_ledger_outcome(ledger_id=row.id, status=expiry)
                # ROB-719 gap C: converge the proposal rung in the same pass —
                # previously expiry evidence needed a second non-dry pass (the
                # terminal repair pre-pass) or the rung sweep to reach the
                # rung, because this branch returned before any projection.
                converged = await _converge_kis_proposal_rung(
                    row,
                    ledger_status=expiry,
                    filled_qty=getattr(row, "filled_qty", None),
                )
                if converged is not None:
                    base["proposal_rung"] = converged
            return base
        base["action"] = "noop_pending"
        return base

    if evidence.verdict == FillVerdict.NONE:
        # Missing evidence is not cancellation evidence (absence-as-evidence
        # 금지). True cancels leave positive broker rows and resolve in the
        # PENDING branch via classify_day_order_expiry. Leave the ledger open
        # so tomorrow's reconcile or operator review can still recover fills.
        base["action"] = "noop_no_evidence"
        base["requires_manual_review"] = True
        base["reason"] = (
            "no broker fill evidence in lookback window; ledger left open "
            "instead of marking cancelled"
        )
        return base

    # FILLED or PARTIAL — broker-confirmed values only. Booking is
    # delta-idempotent (ROB-407 커널 패턴): the broker reports *cumulative*
    # filled qty, so repeated reconciles of the same partial row must not
    # re-create journals or double-close sells.
    broker_cum = evidence.filled_qty or Decimal("0")
    already_booked = getattr(row, "filled_qty", None) or Decimal("0")
    delta_qty = broker_cum - already_booked
    avg_price = evidence.avg_price or Decimal("0")
    new_status = "filled" if evidence.verdict == FillVerdict.FILLED else "partial"
    base["delta_qty"] = float(delta_qty)

    if scope == "terminal_only":
        base["action"] = "deferred_fill_booking"
        base["requires_session_reconcile"] = True
        base["new_status"] = new_status
        return base

    if delta_qty <= 0:
        base["action"] = "noop_already_booked"
        if not dry_run:
            await _update_ledger_outcome(
                ledger_id=row.id,
                status=new_status,
                filled_qty=broker_cum,
                avg_fill_price=avg_price,
            )
        return base

    if dry_run:
        base["action"] = f"would_book_{new_status}"
        return base

    trade_id = await _save_order_fill(
        symbol=row.symbol,
        instrument_type=row.instrument_type,
        side=row.side,
        price=float(avg_price),
        quantity=float(delta_qty),
        total_amount=float(avg_price) * float(delta_qty),
        fee=float(row.fee or 0.0),
        currency=row.currency or "KRW",
        account="kis",
        order_id=order_no,
    )

    journal_id: int | None = getattr(row, "journal_id", None)
    if row.side == "buy" and journal_id is None:
        buy_preview = {
            "price": float(avg_price),
            "quantity": float(broker_cum),
            "estimated_value": float(avg_price) * float(broker_cum),
        }
        journal_result = await _create_trade_journal_for_buy(
            symbol=row.symbol,
            market_type=row.instrument_type,
            preview=buy_preview,
            thesis=(row.thesis or "").strip() or "reconciled fill",
            strategy=(row.strategy or "").strip() or "reconciled fill",
            target_price=float(row.target_price)
            if row.target_price is not None
            else None,
            stop_loss=float(row.stop_loss) if row.stop_loss is not None else None,
            min_hold_days=row.min_hold_days,
            notes=row.notes,
            indicators_snapshot=row.indicators_snapshot,
            account_type="live",
            account="kis",
            correlation_id=getattr(row, "correlation_id", None),
        )
        journal_id = journal_result.get("journal_id")
        if trade_id and journal_id:
            await _link_journal_to_fill(
                row.symbol, trade_id, account_type="live", account="kis"
            )
    elif row.side == "sell":
        close_result = await _close_journals_on_sell(
            # Cumulative evidence does not identify a trustworthy fill time for this delta.
            exit_at=None,
            symbol=row.symbol,
            sell_quantity=float(delta_qty),
            sell_price=float(avg_price),
            exit_reason=row.exit_reason or row.reason,
            account_type="live",
            account="kis",
        )
        base["journals_closed"] = close_result["journals_closed"]
        base["closed_journal_ids"] = close_result["closed_ids"]
        base["realized_pnl_pct"] = close_result["total_pnl_pct"]
        # ROB-544: label the basis. realized_pnl_pct is the FIFO lot /
        # journal-entry basis (per-lot entry_price), NOT the account-average
        # pchs_avg_pric shown in place_order preview / get_holdings.
        base["realized_pnl_basis"] = close_result.get(
            "realized_pnl_basis", "journal_entry"
        )
        # Explicit alias so the journal-entry semantics are unambiguous to
        # consumers that already read realized_pnl_pct for back-compat.
        base["journal_pnl_pct"] = close_result["total_pnl_pct"]

    await _update_ledger_outcome(
        ledger_id=row.id,
        status=new_status,
        filled_qty=broker_cum,
        avg_fill_price=avg_price,
        trade_id=trade_id,
        journal_id=journal_id,
    )
    # Historical terminal rows are handled by the repair pre-pass. A fill
    # booked during this scan must project immediately in the same reconcile.
    converged = await _converge_kis_proposal_rung(
        row,
        ledger_status=new_status,
        filled_qty=broker_cum,
    )
    if converged is not None:
        base["proposal_rung"] = converged
    base["action"] = f"booked_{new_status}"
    base["trade_id"] = trade_id
    base["journal_id"] = journal_id
    return base


async def kis_live_reconcile_orders_impl(
    *,
    symbol: str | None = None,
    order_id: str | None = None,
    dry_run: bool = True,
    limit: int = 100,
    scope: Literal["full", "terminal_only"] = "full",
) -> dict[str, Any]:
    """Reconcile accepted/pending live KR orders against broker fill evidence."""
    projection_repair = {
        "candidates": 0,
        "converged": 0,
        "failed": 0,
        "anomalies": {},
        "scan": {"skipped": "dry_run"},
    }
    if not dry_run:
        try:
            projection_repair = await _repair_terminal_kis_proposal_projections(
                symbol=symbol, order_id=order_id, limit=limit
            )
        except Exception as exc:  # noqa: BLE001 - unknown origin cannot authorize a write
            logger.error(
                "KIS terminal projection unavailable: error_class=%s",
                type(exc).__name__,
            )
            return {
                "success": False,
                "account_mode": "kis_live",
                "scope": scope,
                "requires_manual_review": True,
                "error": type(exc).__name__,
            }
    # ROB-1284: the ledger-driven repair above can only reach rungs whose ledger
    # row is a listed projection candidate. This rung-driven sweep closes the
    # remainder — untruncated, evidence-first, no broker call.
    rung_sweep = await run_resting_rung_sweep(dry_run=dry_run)
    try:
        open_total = await _count_open_ledger_rows(symbol=symbol, order_no=order_id)
        beyond_reach = await _count_beyond_reach_ledger_rows(
            symbol=symbol, order_no=order_id
        )
        (
            manual_review_total,
            manual_review_open,
        ) = await _count_manual_review_ledger_rows(symbol=symbol, order_no=order_id)
        rows = await _list_open_ledger_rows(
            symbol=symbol, order_no=order_id, limit=limit
        )
        automatic_rows = [
            r for r in rows if not getattr(r, "_auto_reconcile_held", False)
        ]
        _scanned_oldest, _scanned_newest = scanned_row_bounds(automatic_rows)
    except Exception as exc:
        logger.exception("Failed to list open kis_live ledger rows: %s", exc)
        return {
            "success": False,
            "error": str(exc) or exc.__class__.__name__,
            "account_mode": "kis_live",
            "scope": scope,
            "requires_manual_review": True,
        }

    reconciled: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        try:
            outcome = await _reconcile_one_ledger_row(row, dry_run=dry_run, scope=scope)
        except Exception as exc:
            logger.warning("reconcile failed for order_no=%s: %s", row.order_no, exc)
            outcome = {
                "ledger_id": row.id,
                "order_id": row.order_no,
                "verdict": "anomaly",
                "error": str(exc) or exc.__class__.__name__,
            }
        reconciled.append(outcome)
        verdict = str(outcome.get("verdict", "anomaly"))
        counts[verdict] = counts.get(verdict, 0) + 1
        if outcome.get("action") == "deferred_fill_booking":
            counts["deferred_fill_booking"] = counts.get("deferred_fill_booking", 0) + 1

    if manual_review_total:
        counts["requires_manual_review"] = manual_review_total

    if rows:
        message = (
            f"Reconciled {len(reconciled)} live order(s) (dry_run={dry_run}): {counts}"
        )
    else:
        # ROB-487 UX: 후보 0건(모든 ledger 행이 terminal)을 누락과 구분해 표기.
        message = (
            "No open candidates (all ledger rows terminal) — nothing to reconcile "
            f"(dry_run={dry_run})"
        )
    automatic_open = max(0, open_total - manual_review_open)
    coverage = candidate_scan_coverage(
        scanned=len(automatic_rows),
        open_total=automatic_open,
        limit=limit,
        oldest_scanned_at=_scanned_oldest,
        newest_scanned_at=_scanned_newest,
        now=datetime.datetime.now(datetime.UTC),
        scan_order=(
            _KR_OPEN_SCAN_ORDER_WITH_HELD
            if manual_review_total
            else _KR_OPEN_SCAN_ORDER
        ),
        probeable_open=max(0, automatic_open - beyond_reach),
    )
    if manual_review_total:
        coverage["manual_review_open"] = manual_review_open
        coverage["manual_review_total"] = manual_review_total
        coverage["total_open_including_manual_review"] = open_total
    return {
        "success": True,
        "account_mode": "kis_live",
        "dry_run": dry_run,
        "scope": scope,
        "counts": counts,
        "reconciled": reconciled,
        "proposal_projection_repair": projection_repair,
        "proposal_rung_sweep": rung_sweep,
        "candidate_scan": coverage,
        "message": message,
    }


async def list_kis_live_orders_by_report_item_uuid(
    report_item_uuid: uuid.UUID,
) -> list[dict[str, Any]]:
    """ROB-473 — live KR orders linked to a report item (audit).

    ROB-554 — projects via the shared LinkedOrderView (account_mode ->
    account_scope, market="kr") so KR and US/crypto share one field mapping.
    """
    from app.services.investment_reports.linked_orders import (
        project_kis_live_order,
    )

    async with _order_session_factory()() as db:
        rows = (
            (
                await db.execute(
                    select(KISLiveOrderLedger)
                    .where(KISLiveOrderLedger.report_item_uuid == report_item_uuid)
                    .order_by(KISLiveOrderLedger.id.desc())
                )
            )
            .scalars()
            .all()
        )
    return [project_kis_live_order(r).model_dump(mode="json") for r in rows]


async def bind_pilot_ledger_identity(
    *,
    signal_id: str,
    order_no: str,
    branch_no: str,
    symbol: str,
    side: str,
    price: int,
    claimed_at: datetime.datetime,
    repair_branch: bool,
    quantity: int = 1,
) -> bool:
    """Verify independently persisted ownership before any pilot recovery."""
    day = claimed_at.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    async with _order_session_factory()() as db, db.begin():
        row = await db.scalar(
            select(KISLiveOrderLedger)
            .where(
                KISLiveOrderLedger.order_no == order_no,
                KISLiveOrderLedger.idempotency_key == signal_id,
                KISLiveOrderLedger.strategy == "kis_live_p2_nxt",
                KISLiveOrderLedger.symbol == symbol,
                KISLiveOrderLedger.side == side,
                KISLiveOrderLedger.price == price,
                KISLiveOrderLedger.quantity == quantity,
                KISLiveOrderLedger.trade_date >= day,
                KISLiveOrderLedger.trade_date < day + datetime.timedelta(days=1),
            )
            .with_for_update()
        )
        if row is None:
            return False
        if row.krx_fwdg_ord_orgno is None and repair_branch:
            row.krx_fwdg_ord_orgno = branch_no
        return row.krx_fwdg_ord_orgno == branch_no or row.krx_fwdg_ord_orgno is None

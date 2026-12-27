"""ROB-407 — 제네릭 live 주문 accepted-only ledger + evidence-gated reconcile.

US/해외(equity_us)·crypto(crypto) live 주문 전용. KR domestic은 kis_live_ledger.py 유지.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timezone import now_kst
from app.mcp_server.tooling.booking_errors import _is_retryable_database_error
from app.mcp_server.tooling.evidence_boundary import EvidenceBoundary
from app.mcp_server.tooling.fx_pnl import FxRateCapture, capture_reconcile_spot_fx
from app.mcp_server.tooling.kis_live_ledger import _order_session_factory, _to_float
from app.mcp_server.tooling.live_order_evidence import (
    classify_live_evidence_boundary,
    get_evidence_adapter,
)
from app.mcp_server.tooling.order_journal import (
    _add_delta_sell_pnl,
    _advance_trade_for_later_delta,
    _close_journals_on_sell,
    _create_trade_journal_for_buy,
    _link_journal_to_fill,
    _save_order_fill,
    _sell_pnl_is_partial,
)
from app.mcp_server.tooling.proposal_rung_convergence import (
    candidate_scan_coverage,
    run_resting_rung_sweep,
    scanned_row_bounds,
)
from app.models.review import LiveOrderLedger
from app.services.brokers.kis.mock_scalping_exec.fill_evidence import (
    FillVerdict,
)
from app.services.execution_ledger.recorded_fills import (
    load_order_fill_facts,
    recorded_fill_qty_for_order,
)
from app.services.live_correlation import live_correlation_id
from app.services.live_place_provenance import publish_place_time_forecast

_LIVE_MARKET_TO_INSTRUMENT = {"us": "equity_us", "crypto": "crypto"}

_FILLED_QTY_STEP = Decimal("0.00000001")  # review.live_order_ledger Numeric(20, 8)
_OPEN_STATUSES = ("accepted", "pending", "partial")

logger = logging.getLogger(__name__)


def _to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


async def _save_live_order_ledger(
    *,
    broker: str,
    account_scope: str,
    market: str,
    symbol: str,
    exchange: str | None,
    market_symbol: str | None,
    side: str,
    order_kind: str,
    quantity: float | None,
    price: float | None,
    amount: float | None,
    currency: str | None,
    order_no: str | None,
    order_time: str | None,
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
    dt_approval_issue_id: str | None = None,
    dt_requester_agent_id: str | None = None,
    dt_caller_source: str | None = None,
    report_item_uuid: uuid.UUID | None = None,
    approval_hash: str | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> int:

    async with _order_session_factory()() as db:
        row = LiveOrderLedger(
            trade_date=datetime.now(UTC),
            broker=broker,
            account_scope=account_scope,
            market=market,
            symbol=symbol,
            exchange=exchange,
            market_symbol=market_symbol,
            side=side,
            order_kind=order_kind,
            quantity=_to_decimal(quantity),
            price=_to_decimal(price),
            amount=_to_decimal(amount),
            currency=currency,
            order_no=order_no,
            order_time=order_time,
            status=status,
            lifecycle_state="accepted" if status == "accepted" else "rejected",
            response_code=response_code,
            response_message=response_message,
            raw_response=raw_response,
            reason=reason,
            thesis=thesis,
            strategy=strategy,
            target_price=_to_decimal(target_price),
            stop_loss=_to_decimal(stop_loss),
            min_hold_days=min_hold_days,
            notes=notes,
            exit_reason=exit_reason,
            exit_intent=exit_intent,
            indicators_snapshot=indicators_snapshot,
            dt_approval_issue_id=dt_approval_issue_id,
            dt_requester_agent_id=dt_requester_agent_id,
            dt_caller_source=dt_caller_source,
            report_item_uuid=report_item_uuid,
            approval_hash=approval_hash,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        db.add(row)
        # flush assigns the PK inside the transaction; read it before commit so
        # we never issue a post-commit refresh (a concurrent delete of this row —
        # e.g. another xdist worker truncating the table — would make refresh fail).
        await db.flush()
        ledger_id = row.id
        await db.commit()
        return ledger_id


async def _load_live_ledger_row(ledger_id: int) -> LiveOrderLedger | None:
    async with _order_session_factory()() as db:
        row = await db.get(LiveOrderLedger, ledger_id)
        if row is not None:
            db.expunge(row)
        return row


def _derive_live_send_status(*, rt_cd: str | None, order_no: str | None) -> str:
    """rt_cd=='0' (또는 order_no 존재) → accepted, 그 외 rejected."""
    if rt_cd is not None and str(rt_cd) not in ("0", ""):
        return "rejected"
    if order_no:
        return "accepted"
    return "rejected" if rt_cd not in (None, "0", "") else "accepted"


async def _count_open_live_ledger_rows(
    *,
    market: str | None,
    broker: str | None,
    symbol: str | None,
    order_no: str | None,
) -> int:
    """Total open rows ignoring the scan limit (ROB-1284 AC3 truncation proof)."""
    async with _order_session_factory()() as db:
        stmt = (
            select(func.count())
            .select_from(LiveOrderLedger)
            .where(LiveOrderLedger.status.in_(("accepted", "pending", "partial")))
        )
        if market:
            stmt = stmt.where(LiveOrderLedger.market == market)
        if broker:
            stmt = stmt.where(LiveOrderLedger.broker == broker)
        if symbol:
            stmt = stmt.where(LiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(LiveOrderLedger.order_no == order_no)
        return int((await db.execute(stmt)).scalar_one())


# ROB-719 gap D+A — mirrors the UsOverseasEvidenceAdapter evidence window:
# ``_find_us_order_in_recent_history`` (orders_modify_cancel.py) probes
# TTTS3035R over an order-date-anchored window bounded by the documented
# ~90-day depth (operator probe 2026-09-25 returned orders back to 07-17), so
# a KIS row older than that can never produce evidence.
_KIS_US_HISTORY_LOOKBACK_DAYS = 90

# Documented scan order for the open-row candidate scan (ROB-719 gap D):
# evidence-reachable rows first (order_no present; KIS rows inside the
# ~90-day TTTS3035R history window), beyond-reach rows only in leftover
# slots, created_at ASC + id ASC inside each tier.
_US_OPEN_SCAN_ORDER = (
    "evidence-reachable first (order_no present; kis rows inside the "
    "~90-day TTTS3035R history window), then created_at ASC, id ASC; "
    "beyond-reach rows fill only leftover slots"
)


def _live_beyond_reach_clause() -> Any:
    """Open rows that can never produce broker evidence this scan.

    A missing/blank ``order_no`` is unmatchable for every adapter, and a KIS
    row older than ``_KIS_US_HISTORY_LOOKBACK_DAYS`` sits outside the adapter's
    evidence window.  Upbit rows have no history-depth cap — only the missing
    key deprioritizes them.
    """
    # The adapter's probe window is date-granular (order_date-1 .. today,
    # bounded by the ~90-day depth) while this cutoff is an exact timestamp,
    # so a row right at the boundary may still be probeable but ranks beyond
    # reach — ordering-only, conservative side.
    kis_cutoff = datetime.now(UTC) - timedelta(days=_KIS_US_HISTORY_LOOKBACK_DAYS)
    return or_(
        LiveOrderLedger.order_no.is_(None),
        func.trim(LiveOrderLedger.order_no) == "",
        and_(
            LiveOrderLedger.broker == "kis",
            LiveOrderLedger.created_at < kis_cutoff,
        ),
    )


async def _count_beyond_reach_live_ledger_rows(
    *,
    market: str | None,
    broker: str | None,
    symbol: str | None,
    order_no: str | None,
) -> int:
    """Open rows beyond broker evidence reach (ROB-719 gap D reporting)."""
    async with _order_session_factory()() as db:
        stmt = (
            select(func.count())
            .select_from(LiveOrderLedger)
            .where(LiveOrderLedger.status.in_(("accepted", "pending", "partial")))
            .where(_live_beyond_reach_clause())
        )
        if market:
            stmt = stmt.where(LiveOrderLedger.market == market)
        if broker:
            stmt = stmt.where(LiveOrderLedger.broker == broker)
        if symbol:
            stmt = stmt.where(LiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(LiveOrderLedger.order_no == order_no)
        return int((await db.execute(stmt)).scalar_one())


async def _list_open_live_ledger_rows(
    *,
    market: str | None,
    broker: str | None,
    symbol: str | None,
    order_no: str | None,
    limit: int,
) -> list[LiveOrderLedger]:
    """Open rows in the aged ``_US_OPEN_SCAN_ORDER`` (ROB-719 gap D)."""
    async with _order_session_factory()() as db:
        stmt = select(LiveOrderLedger).where(
            LiveOrderLedger.status.in_(("accepted", "pending", "partial"))
        )
        if market:
            stmt = stmt.where(LiveOrderLedger.market == market)
        if broker:
            stmt = stmt.where(LiveOrderLedger.broker == broker)
        if symbol:
            stmt = stmt.where(LiveOrderLedger.symbol == symbol)
        if order_no:
            stmt = stmt.where(LiveOrderLedger.order_no == order_no)
        stmt = stmt.order_by(
            _live_beyond_reach_clause().asc(),
            LiveOrderLedger.created_at.asc(),
            LiveOrderLedger.id.asc(),
        ).limit(limit)
        rows = list((await db.execute(stmt)).scalars().all())
        for r in rows:
            db.expunge(r)
        return rows


async def _update_live_ledger_outcome(
    *,
    ledger_id: int,
    status: str,
    filled_qty: Decimal | None = None,
    avg_fill_price: Decimal | None = None,
    trade_id: int | None = None,
    journal_id: int | None = None,
    buy_fx_rate: Decimal | None = None,
    sell_fx_rate: Decimal | None = None,
    fx_pnl_krw: Decimal | None = None,
    security_pnl_usd: Decimal | None = None,
    security_pnl_krw: Decimal | None = None,
    total_pnl_krw: Decimal | None = None,
    fx_rate_source: str | None = None,
    fx_pnl_accuracy: str | None = None,
    last_reconcile_detail: dict[str, str] | None = None,
    db: AsyncSession | None = None,
) -> None:
    async with (
        nullcontext(db) if db is not None else _order_session_factory()()
    ) as session:
        row = await session.get(LiveOrderLedger, ledger_id, with_for_update=db is None)
        if row is None:
            return
        # Do not resurrect an operator-inferred terminal row from a stale
        # pending reconciliation. Broker-confirmed terminal evidence may correct it.
        if (row.last_reconcile_detail or {}).get(
            "reason_code"
        ) == "expired_inference:kis_us_day_order_no_broker_original" and status in (
            "accepted",
            "pending",
        ):
            return
        row.status = status
        # lifecycle_state mirrors status for live
        row.lifecycle_state = status
        if last_reconcile_detail:
            row.last_reconcile_detail = last_reconcile_detail
        elif last_reconcile_detail == {}:
            # A clean first Upbit booking resolves only its previous evidence block.
            previous = row.last_reconcile_detail or {}
            if str(previous.get("reason_code")).startswith("fill_facts_"):
                row.last_reconcile_detail = {
                    key: value
                    for key, value in previous.items()
                    if key not in {"reason_code", "detail"}
                } or None
        if filled_qty is not None:
            row.filled_qty = filled_qty
        if avg_fill_price is not None:
            row.avg_fill_price = avg_fill_price
        if trade_id is not None:
            row.trade_id = trade_id
        if journal_id is not None:
            row.journal_id = journal_id

        if buy_fx_rate is not None:
            row.buy_fx_rate = buy_fx_rate
        if sell_fx_rate is not None:
            row.sell_fx_rate = sell_fx_rate
        if fx_pnl_krw is not None:
            row.fx_pnl_krw = fx_pnl_krw
        if security_pnl_usd is not None:
            row.security_pnl_usd = security_pnl_usd
        if security_pnl_krw is not None:
            row.security_pnl_krw = security_pnl_krw
        if total_pnl_krw is not None:
            row.total_pnl_krw = total_pnl_krw
        if fx_rate_source is not None:
            row.fx_rate_source = fx_rate_source
        if fx_pnl_accuracy is not None:
            row.fx_pnl_accuracy = fx_pnl_accuracy

        row.reconciled_at = datetime.now(UTC)
        if db is None:
            await session.commit()


async def _converge_proposal_rung(
    row: LiveOrderLedger,
    *,
    terminal_state: str,
    filled_qty: Decimal | None,
) -> dict[str, Any] | None:
    """Project reconciled broker evidence onto the order_proposal rung (ROB-816).

    A cancel with ``filled_qty`` closes the order's own rung in one write that
    keeps the quantity.

    The live ledger row is the booking source of truth; the proposal rung is a
    downstream projection, so any failure here is logged and swallowed — it must
    never turn a successful reconcile into an anomaly, nor block the ledger from
    booking. Runs in its own committed session (mirrors the other reconcile
    helpers). Returns a small summary for the reconcile outcome dict, or ``None``
    when no matching open rung exists.

    Caveat: once a full-fill / cancel flips the ledger row to a terminal status
    it drops out of ``_list_open_live_ledger_rows``, so a *swallowed* failure
    here is not retried by a later reconcile pass. That is why the failure is
    logged at ERROR with the ledger id (alertable) rather than silently. A
    guaranteed-convergence proposal-rung reconcile sweep is tracked as follow-up.
    """
    from app.services.order_proposals import OrderProposalsService

    try:
        async with _order_session_factory()() as db:
            service = OrderProposalsService(db)
            if terminal_state == "cancelled" and filled_qty:
                rung = await _cancel_own_rung(service, row, filled_qty)
            else:
                scope = getattr(row, "account_scope", None)
                account_mode = "upbit" if scope == "upbit_live" else scope
                rung = await service.record_fill_evidence(
                    correlation_id=getattr(row, "correlation_id", None),
                    broker_order_id=row.order_no,
                    filled_qty=filled_qty,
                    terminal_state=terminal_state,
                    now=datetime.now(UTC),
                    account_mode=account_mode,
                )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - projection is best-effort
        logger.error(
            "proposal rung convergence failed ledger_id=%s order_no=%s "
            "terminal_state=%s: %s",
            row.id,
            row.order_no,
            terminal_state,
            exc,
        )
        return {"converged": False, "error": str(exc) or exc.__class__.__name__}
    if rung is None:
        return None
    return {"converged": True, "proposal_rung_state": rung.state}


async def _cancel_own_rung(
    service: Any, row: LiveOrderLedger, filled_qty: Decimal
) -> Any:
    """Close this Upbit order's own rung as cancelled with its quantity."""
    order: dict[str, Any] = {
        "broker_order_id": row.order_no,
        "idempotency_key": row.idempotency_key,
        "account_mode": "upbit",
    }
    owner = await service.find_order_rung(**order)
    if owner is None:
        return None
    # The rung's own symbol: a proposal may hold the bare "BTC" form.
    rung_id, symbol, market = owner
    return await service.record_fill_evidence_for_rung(
        rung_id=rung_id,
        correlation_id=None,
        symbol=symbol,
        market=market,
        filled_qty=filled_qty,
        terminal_state="cancelled",
        now=datetime.now(UTC),
        **order,
    )


async def _recorded_positive_fill_qty(row: LiveOrderLedger) -> Decimal:
    """Recorded fill evidence for the boundary: ledger row + execution_ledger.

    The ledger row's own ``filled_qty`` is the cheap check; a row that never
    booked (e.g. partial recorded only in ``execution_ledger`` by another
    writer) still counts via the shared order-identity read.
    """
    recorded = _to_decimal(row.filled_qty) or Decimal("0")
    if recorded > 0:
        return recorded
    order_no = str(row.order_no or "").strip()
    if not order_no:
        return Decimal("0")
    async with _order_session_factory()() as db:
        return await recorded_fill_qty_for_order(
            db,
            broker=row.broker,
            instrument_type=_LIVE_MARKET_TO_INSTRUMENT.get(row.market, row.market),
            symbol=row.symbol,
            side=row.side,
            currency=row.currency,
            broker_order_id=order_no,
            order_time=row.trade_date,
        )


async def _record_live_boundary_block(
    *,
    ledger_id: int,
    reason_code: str | None,
    detail: str,
    db: AsyncSession | None = None,
) -> None:
    """Persist an evidence-boundary block on the row without closing it.

    ``last_reconcile_detail`` carries the reason so dry-runs, review queues
    and later passes can see why the row stayed open; ``status``,
    ``lifecycle_state`` and ``reconciled_at`` are untouched, so the open
    scan re-selects the row and it stays inside the unreconciled-age
    metrics (``reconciled_at IS NULL``).
    """
    async with (
        nullcontext(db) if db is not None else _order_session_factory()()
    ) as session:
        fill_block = bool(reason_code and reason_code.startswith("fill_facts_"))
        row = await session.get(
            LiveOrderLedger, ledger_id, with_for_update=db is None and fill_block
        )
        if row is None:
            return
        # A slower evidence read must not replace a concurrent booking's audit.
        if fill_block and (row.status not in _OPEN_STATUSES or row.filled_qty):
            return
        row.last_reconcile_detail = {
            "reason_code": reason_code,
            "detail": detail,
        }
        if db is None:
            await session.commit()


async def _reconcile_one_live_row(
    row: LiveOrderLedger,
    *,
    dry_run: bool,
    allow_booking_time: bool = False,
    scope: Literal["full", "terminal_only"] = "full",
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ledger_id": row.id,
        "order_id": row.order_no,
        "broker": row.broker,
        "market": row.market,
        "symbol": row.symbol,
    }
    adapter = get_evidence_adapter(row.broker)
    evidence = await adapter.fetch_evidence(row)
    base["verdict"] = evidence.verdict.value

    # hk 4606 — shared evidence boundary, identical for full and
    # terminal_only scope: contradictory/incomplete broker evidence must
    # never close the order nor book a fill.
    recorded_fill_qty = Decimal("0")
    if evidence.verdict in (FillVerdict.EXPIRED, FillVerdict.CANCELLED):
        recorded_fill_qty = await _recorded_positive_fill_qty(row)
    boundary = classify_live_evidence_boundary(
        broker=row.broker,
        evidence=evidence,
        recorded_fill_qty=recorded_fill_qty,
    )
    if boundary.boundary is not EvidenceBoundary.USABLE:
        base["action"] = "noop_evidence_boundary"
        base["requires_manual_review"] = True
        base["reason_code"] = boundary.reason_code
        base["reason"] = boundary.detail
        if not dry_run:
            await _record_live_boundary_block(
                ledger_id=row.id,
                reason_code=boundary.reason_code,
                detail=boundary.detail,
            )
        return base

    if evidence.verdict == FillVerdict.PENDING:
        base["action"] = "noop_pending"
        if evidence.reason_code:
            base["reason_code"] = evidence.reason_code
        if evidence.reason_code == "not_found":
            # ROB-719 gap A: the order is absent from the broker's evidence
            # window — for KIS US an order-date-anchored TTTS3035R probe
            # bounded by the ~90-day depth, so an order older than that (or
            # one without a derivable order date) looks identical to a
            # genuinely live one.  Absence is still not expiry evidence and
            # the ledger stays open, but the silent noop made aged-out DAY
            # orders invisible forever; flag them so dry-runs and review
            # queues can see the cohort.
            base["requires_manual_review"] = True
            base["reason"] = evidence.detail or (
                "order not found in broker evidence window"
            )
        return base

    if evidence.verdict == FillVerdict.EXPIRED:
        base["action"] = "would_mark_expired" if dry_run else "marked_expired"
        if not dry_run:
            await _update_live_ledger_outcome(ledger_id=row.id, status="expired")
            # Proposal rungs have no separate expired state; expiry is a
            # terminal cancel-family outcome there, while the ledger preserves
            # the more precise broker-facing ``expired`` vocabulary.
            converged = await _converge_proposal_rung(
                row, terminal_state="cancelled", filled_qty=None
            )
            if converged is not None:
                base["proposal_rung"] = converged
        return base

    if evidence.verdict == FillVerdict.CANCELLED:
        base["action"] = "would_mark_cancelled" if dry_run else "marked_cancelled"
        if not dry_run:
            await _update_live_ledger_outcome(ledger_id=row.id, status="cancelled")
            converged = await _converge_proposal_rung(
                row, terminal_state="cancelled", filled_qty=None
            )
            if converged is not None:
                base["proposal_rung"] = converged
        return base

    if evidence.verdict == FillVerdict.NONE:
        base["action"] = "noop_no_evidence"
        base["requires_manual_review"] = True
        base["reason_code"] = evidence.reason_code
        base["reason"] = evidence.detail or (
            "no broker fill evidence; ledger left open instead of marking cancelled"
        )
        return base

    # FILLED / PARTIAL — broker 확정값. 델타 멱등 booking.
    broker_cum = evidence.filled_qty or Decimal("0")
    already = row.filled_qty or Decimal("0")
    delta = broker_cum - already
    avg_price = evidence.avg_price or Decimal("0")
    new_status = "filled" if evidence.verdict == FillVerdict.FILLED else "partial"
    if new_status == "partial" and evidence.order_cancelled:
        # Nothing more can fill, so booking the fill also closes the row.
        new_status = "cancelled"
    base["filled_qty"] = float(broker_cum)
    base["avg_price"] = float(avg_price)
    base["delta_qty"] = float(delta)

    rung_terminal = {"filled": "filled", "cancelled": "cancelled"}.get(
        new_status, "partially_filled"
    )

    if scope == "terminal_only":
        base["action"] = "deferred_fill_booking"
        base["requires_session_reconcile"] = True
        return base

    if dry_run:
        if delta <= 0:
            closes = new_status == "cancelled" and row.status in _OPEN_STATUSES
            base["action"] = (
                "would_mark_cancelled"
                if closes and delta == 0
                else "noop_already_booked"
            )
            return base
        return await _apply_live_fill(
            row,
            base,
            broker_cum,
            avg_price,
            new_status,
            inline_confirm=allow_booking_time,
            fx_capture=None,
            paid_fee=evidence.paid_fee,
            db=None,
        )

    # Broker and FX reads must finish before the ledger lock. Booked progress
    # only increases, so a positive locked delta was positive at scan time.
    fx_capture = (
        await capture_reconcile_spot_fx() if row.market == "us" and delta > 0 else None
    )
    try:
        async with _order_session_factory()() as db:
            locked = await db.get(
                LiveOrderLedger, row.id, with_for_update={"skip_locked": True}
            )
            if locked is None:
                return {**base, "action": "skipped_row_locked"}

            rounded = broker_cum.quantize(_FILLED_QTY_STEP, rounding=ROUND_HALF_UP)
            # Preserve the original audit precision when exact.
            if rounded != broker_cum:
                broker_cum = rounded
            booked = locked.filled_qty or Decimal(0)
            delta = broker_cum - booked
            base.update(filled_qty=float(broker_cum), delta_qty=float(delta))
            if delta < 0:
                base["action"] = "noop_stale_evidence"
                if booked == already:
                    reason = f"broker filled {broker_cum} is below booked {booked}"
                    base.update(
                        requires_manual_review=True,
                        reason_code="evidence_contradiction",
                        reason=reason,
                    )
                    locked.last_reconcile_detail = {
                        "reason_code": "evidence_contradiction",
                        "detail": reason,
                    }
                    await db.commit()
                return base
            if delta == 0:
                if locked.status != row.status and locked.status not in _OPEN_STATUSES:
                    return {**base, "action": "noop_terminal"}
                base["action"] = (
                    "marked_cancelled"
                    if new_status == "cancelled" and locked.status in _OPEN_STATUSES
                    else "noop_already_booked"
                )
                # A cancel with nothing new keeps the booked quantity and
                # average: the latest snapshot may only carry the limit price.
                booked_values = (
                    {}
                    if new_status == "cancelled"
                    else {"filled_qty": broker_cum, "avg_fill_price": avg_price}
                )
                await _update_live_ledger_outcome(
                    db=db, ledger_id=row.id, status=new_status, **booked_values
                )
            else:
                await _apply_live_fill(
                    locked,
                    base,
                    broker_cum,
                    avg_price,
                    new_status,
                    inline_confirm=allow_booking_time,
                    fx_capture=fx_capture,
                    paid_fee=evidence.paid_fee,
                    db=db,
                )
            await db.commit()
    except Exception as exc:
        if not _is_retryable_database_error(exc):
            raise
        return {
            "ledger_id": row.id,
            "order_id": row.order_no,
            "verdict": "deferred",
            "action": "deferred_transient_retryable",
            "retryable": True,
            "error": type(exc).__name__,
        }

    # A refused later delta books nothing, but the broker's fill still stands.
    # Its row stays open, so its rung is not cancelled either.
    refused = base["action"] in (
        "noop_unverified_trade",
        "noop_inconsistent_fill_price",
    )
    if refused and rung_terminal == "cancelled":
        rung_terminal = "partially_filled"
    if refused or base["action"] in (
        "booked",
        "noop_already_booked",
        "marked_cancelled",
    ):
        converged = await _converge_proposal_rung(
            row, terminal_state=rung_terminal, filled_qty=broker_cum
        )
        if converged is not None:
            base["proposal_rung"] = converged
    return base


def _without_fee_marker(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop the missing-fee marker and keep any other review evidence."""
    if not detail:
        return detail
    cleaned = {key: value for key, value in detail.items() if key != "fee_reason"}
    if cleaned.get("reason_code") == "fee_not_recorded":
        del cleaned["reason_code"]
    return cleaned or None


async def _apply_live_fill(
    row: LiveOrderLedger,
    base: dict[str, Any],
    broker_cum: Decimal,
    avg_price: Decimal,
    new_status: str,
    *,
    inline_confirm: bool,
    fx_capture: FxRateCapture | None,
    paid_fee: Decimal | None,
    db: AsyncSession | None,
) -> dict[str, Any]:
    """A preview uses the scan. Only a caller holding the lock may write."""
    already = row.filled_qty or Decimal(0)
    delta = broker_cum - already
    first_upbit_booking = row.broker == "upbit" and already == 0
    facts = None
    fee: Decimal | None = None
    detail: dict[str, str] = {}
    if first_upbit_booking:
        async with (
            nullcontext(db) if db is not None else _order_session_factory()()
        ) as session:
            facts, reason = await load_order_fill_facts(
                session,
                broker=row.broker,
                instrument_type=_LIVE_MARKET_TO_INSTRUMENT.get(row.market, row.market),
                symbol=row.symbol,
                side=row.side,
                currency=row.currency,
                broker_order_id=row.order_no,
                order_time=row.trade_date,
                broker_quantity=broker_cum,
            )
        if facts is not None:
            base["filled_at"] = facts.filled_at.isoformat()
            fee = facts.fee if facts.fee is not None else paid_fee
            base["fee"] = str(fee) if fee is not None else None
            if fee is None:
                base["fee_reason"] = "fee_not_recorded"
                detail["reason_code"] = "fee_not_recorded"
        elif inline_confirm:
            base["fill_time_basis"] = "booking_time"
            fee = paid_fee
            if fee is not None:
                base["fee"] = str(fee)
        else:
            base.update(
                action="noop_fill_facts_unproven",
                requires_manual_review=True,
                reason_code=reason,
            )
            if db is not None:
                await _record_live_boundary_block(
                    db=db,
                    ledger_id=row.id,
                    reason_code=reason,
                    detail="First Upbit booking requires proven execution ledger fills",
                )
            return base

    if db is None:
        base["action"] = "would_book"
        return base

    later_delta = already > 0
    fill_price = avg_price
    if later_delta:
        fill_price, refusal = await _advance_trade_for_later_delta(
            db,
            trade_id=row.trade_id,
            account=row.broker,
            symbol=row.symbol,
            side=row.side,
            booked_qty=already,
            booked_avg=row.avg_fill_price,
            cumulative_qty=broker_cum,
            cumulative_avg=avg_price,
            # Cumulative for the whole order, so it replaces the trade's fee.
            fee=paid_fee,
        )
        if refusal:
            base.update(refusal)
            await _record_live_boundary_block(
                db=db,
                ledger_id=row.id,
                reason_code=refusal["reason_code"],
                detail=refusal["reason"],
            )
            return base
        trade_id = row.trade_id
        if paid_fee is not None:
            # The trade now carries the order's fee.
            row.last_reconcile_detail = _without_fee_marker(row.last_reconcile_detail)
    else:
        trade_id = await _save_order_fill(
            db=db,
            symbol=row.symbol,
            instrument_type=("equity_us" if row.market == "us" else "crypto"),
            side=row.side,
            price=float(avg_price),
            quantity=float(delta),
            total_amount=float(avg_price) * float(delta),
            fee=float(fee or 0),
            **({"trade_date": facts.filled_at} if facts else {}),
            currency=(row.currency or ("USD" if row.market == "us" else "KRW")),
            account=row.broker,
            order_id=row.order_no,
        )
    journal_id = row.journal_id
    fx_summary = None
    if row.side == "buy" and (later_delta or row.journal_id is None):
        lot_qty = delta if later_delta else broker_cum
        jr = await _create_trade_journal_for_buy(
            db=db,
            symbol=row.symbol,
            market_type=("equity_us" if row.market == "us" else "crypto"),
            preview={
                "price": float(fill_price),
                "quantity": float(lot_qty),
                "estimated_value": float(fill_price) * float(lot_qty),
            },
            thesis=(row.thesis or "").strip() or "reconciled fill",
            strategy=(row.strategy or "").strip() or "reconciled fill",
            target_price=float(row.target_price) if row.target_price else None,
            stop_loss=float(row.stop_loss) if row.stop_loss else None,
            min_hold_days=row.min_hold_days,
            notes=row.notes,
            indicators_snapshot=row.indicators_snapshot,
            account_type="live",
            account=row.broker,
            correlation_id=getattr(row, "correlation_id", None),
            buy_fx_rate=float(fx_capture.rate)
            if fx_capture and fx_capture.rate
            else None,
            fx_rate_source=fx_capture.fx_rate_source if fx_capture else None,
            fx_pnl_accuracy=fx_capture.fx_pnl_accuracy if fx_capture else None,
        )
        lot_id = jr.get("journal_id")
        # The ledger keeps the order's first lot.
        journal_id = row.journal_id or lot_id
        if trade_id and lot_id:
            await _link_journal_to_fill(
                db=db,
                symbol=row.symbol,
                trade_id=trade_id,
                journal_id=lot_id,
                account_type="live",
                account=row.broker,
            )
    elif row.side == "sell":
        # ROB-164/ROB-407: re-attach the defensive-trim approval note to the
        # closed journal. The fields were captured at send (order_execution
        # records the order-history audit then; the journal close is deferred
        # here to evidence-gated reconcile).
        dt_ctx = None
        if row.dt_approval_issue_id and row.dt_requester_agent_id:
            from app.mcp_server.tooling.order_validation import DefensiveTrimContext

            dt_ctx = DefensiveTrimContext(
                approval_issue_id=row.dt_approval_issue_id,
                requester_agent_id=row.dt_requester_agent_id,
                approval_verified_at=row.trade_date or datetime.now(UTC),
            )
        fx_summary = await _close_journals_on_sell(
            db=db,
            exit_at=facts.filled_at if facts else None,
            **({"journal_created_before": facts.filled_at} if facts else {}),
            symbol=row.symbol,
            sell_quantity=float(delta),
            sell_price=float(fill_price),
            exit_reason=(row.exit_reason or row.reason),
            account_type="live",
            account=row.broker,
            defensive_trim_ctx=dt_ctx,
            sell_fx_rate=float(fx_capture.rate)
            if fx_capture and fx_capture.rate
            else None,
            fx_rate_source=fx_capture.fx_rate_source if fx_capture else None,
            fx_pnl_accuracy=fx_capture.fx_pnl_accuracy if fx_capture else None,
        )
        # ROB-544: surface the labeled close result for parity with
        # kis_live_reconcile_orders. realized_pnl_pct is the FIFO lot /
        # journal-entry basis (per-lot entry_price), NOT the account-average.
        base["journals_closed"] = fx_summary["journals_closed"]
        base["closed_journal_ids"] = fx_summary["closed_ids"]
        pnl_pct = fx_summary["total_pnl_pct"]
        if first_upbit_booking:
            unmatched = fx_summary.get("unmatched_quantity", Decimal(0))
            if unmatched > 0:
                detail = {
                    "reason_code": "unmatched_sell_quantity",
                    "unmatched_quantity": str(unmatched),
                    "sell_quantity": str(delta),
                }
                if "fee_reason" in base:
                    detail["fee_reason"] = base["fee_reason"]
                base["requires_manual_review"] = True
                base["reason_code"] = detail["reason_code"]
                if not fx_summary["journals_closed"] or unmatched >= delta:
                    pnl_pct = None
        base["realized_pnl_pct"] = pnl_pct
        base["realized_pnl_basis"] = fx_summary.get(
            "realized_pnl_basis", "journal_entry"
        )
        base["journal_pnl_pct"] = pnl_pct
        if later_delta:
            _add_delta_sell_pnl(row, fx_summary)

    if fx_summary:
        # A later delta already added its PnL to the locked row above.  A
        # partial close leaves the first booking's columns NULL.
        pnl_columns = (
            {} if later_delta or _sell_pnl_is_partial(fx_summary) else fx_summary
        )
        await _update_live_ledger_outcome(
            db=db,
            ledger_id=row.id,
            status=new_status,
            filled_qty=broker_cum,
            avg_fill_price=avg_price,
            trade_id=trade_id,
            journal_id=journal_id,
            **({"last_reconcile_detail": detail} if first_upbit_booking else {}),
            buy_fx_rate=Decimal(str(fx_summary["buy_fx_rate"]))
            if fx_summary.get("buy_fx_rate") is not None
            else None,
            sell_fx_rate=Decimal(str(fx_summary["sell_fx_rate"]))
            if fx_summary.get("sell_fx_rate") is not None
            else None,
            fx_pnl_krw=Decimal(str(pnl_columns["fx_pnl_krw"]))
            if pnl_columns.get("fx_pnl_krw") is not None
            else None,
            security_pnl_usd=Decimal(str(pnl_columns["security_pnl_usd"]))
            if pnl_columns.get("security_pnl_usd") is not None
            else None,
            security_pnl_krw=Decimal(str(pnl_columns["security_pnl_krw"]))
            if pnl_columns.get("security_pnl_krw") is not None
            else None,
            total_pnl_krw=Decimal(str(pnl_columns["total_pnl_krw"]))
            if pnl_columns.get("total_pnl_krw") is not None
            else None,
            fx_rate_source=fx_summary.get("fx_rate_source"),
            fx_pnl_accuracy=fx_summary.get("fx_pnl_accuracy"),
        )
        base.update(fx_summary)
        if "unmatched_quantity" in detail:
            base["unmatched_quantity"] = detail["unmatched_quantity"]
    else:
        await _update_live_ledger_outcome(
            db=db,
            ledger_id=row.id,
            status=new_status,
            filled_qty=broker_cum,
            avg_fill_price=avg_price,
            trade_id=trade_id,
            journal_id=journal_id,
            **({"last_reconcile_detail": detail} if first_upbit_booking else {}),
            buy_fx_rate=Decimal(str(fx_capture.rate))
            if fx_capture and fx_capture.rate
            else None,
            fx_rate_source=fx_capture.fx_rate_source if fx_capture else None,
            fx_pnl_accuracy=fx_capture.fx_pnl_accuracy if fx_capture else None,
        )
        if fx_capture:
            base["buy_fx_rate"] = float(fx_capture.rate) if fx_capture.rate else None
            base["fx_rate_source"] = fx_capture.fx_rate_source
            base["fx_pnl_accuracy"] = fx_capture.fx_pnl_accuracy

    base["action"] = "booked"
    base["trade_id"] = trade_id
    base["journal_id"] = journal_id
    return base


async def live_reconcile_orders_impl(
    *,
    market: str | None = None,
    broker: str | None = None,
    symbol: str | None = None,
    order_id: str | None = None,
    dry_run: bool = True,
    limit: int = 100,
    scope: Literal["full", "terminal_only"] = "full",
    rung_sweep: bool = True,
) -> dict[str, Any]:
    if scope == "terminal_only":
        if market != "us" or broker != "kis":
            return {"success": False, "error": "terminal-only requires KIS US"}
        if not dry_run and settings.KIS_US_TERMINAL_AUTO_RECONCILE_ENABLED is not True:
            return {
                "success": False,
                "error": "terminal-only requires KIS_US_TERMINAL_AUTO_RECONCILE_ENABLED",
            }
    # ROB-1284: this path had NO proposal-rung repair pre-pass at all (KIS and
    # Toss each grew one; US/crypto never did), so a rung whose ledger row went
    # terminal without its projection landing stayed `resting` forever. The
    # rung-driven sweep is untruncated and evidence-first, and makes no broker
    # call — see proposal_rung_convergence.
    # ``rung_sweep=False`` books one order without scanning every broker's rungs.
    sweep_report = (
        await run_resting_rung_sweep(dry_run=dry_run) if rung_sweep else {"ran": False}
    )
    try:
        open_total = await _count_open_live_ledger_rows(
            market=market, broker=broker, symbol=symbol, order_no=order_id
        )
        beyond_reach = await _count_beyond_reach_live_ledger_rows(
            market=market, broker=broker, symbol=symbol, order_no=order_id
        )
        rows = await _list_open_live_ledger_rows(
            market=market, broker=broker, symbol=symbol, order_no=order_id, limit=limit
        )
        scanned_oldest, scanned_newest = scanned_row_bounds(rows)
    except Exception as exc:
        logger.exception("Failed to list open live ledger rows: %s", exc)
        return {"success": False, "error": str(exc) or exc.__class__.__name__}

    reconciled: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        try:
            if scope == "terminal_only":
                outcome = await _reconcile_one_live_row(
                    row, dry_run=dry_run, scope=scope
                )
            else:
                outcome = await _reconcile_one_live_row(row, dry_run=dry_run)
        except Exception as exc:
            logger.warning("live reconcile failed order_no=%s: %s", row.order_no, exc)
            outcome = {
                "ledger_id": row.id,
                "order_id": row.order_no,
                "verdict": "anomaly",
                "error": str(exc) or exc.__class__.__name__,
            }
        reconciled.append(outcome)
        v = str(outcome.get("verdict", "anomaly"))
        counts[v] = counts.get(v, 0) + 1

    return {
        "success": True,
        "dry_run": dry_run,
        "counts": counts,
        "reconciled": reconciled,
        "proposal_rung_sweep": sweep_report,
        "candidate_scan": candidate_scan_coverage(
            scanned=len(rows),
            open_total=open_total,
            limit=limit,
            oldest_scanned_at=scanned_oldest,
            newest_scanned_at=scanned_newest,
            now=datetime.now(UTC),
            scan_order=_US_OPEN_SCAN_ORDER,
            probeable_open=open_total - beyond_reach,
        ),
        "message": f"Reconciled {len(reconciled)} live order(s) (dry_run={dry_run}): {counts}",
    }


async def _record_live_order(
    *,
    broker: str,
    account_scope: str,
    market: str,
    normalized_symbol: str,
    exchange: str | None,
    market_symbol: str | None,
    side: str,
    order_kind: str,
    currency: str,
    order_no: str | None,
    order_time: str | None,
    rt_cd: str | None,
    response_message: str | None,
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
    inline_confirm: bool = False,
    dt_approval_issue_id: str | None = None,
    dt_requester_agent_id: str | None = None,
    dt_caller_source: str | None = None,
    report_item_uuid: uuid.UUID | None = None,
    approval_hash: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    price_val = _to_float(dry_run_result.get("price"), default=0.0)
    qty_val = _to_float(dry_run_result.get("quantity"), default=0.0)
    amt_val = _to_float(dry_run_result.get("estimated_value"), default=0.0)
    status = _derive_live_send_status(
        rt_cd=rt_cd, order_no=str(order_no) if order_no else None
    )
    correlation_id = live_correlation_id(
        account_scope=account_scope,
        symbol=normalized_symbol,
        side=side,
        price=Decimal(str(price_val)),
        quantity=Decimal(str(qty_val)),
        kst_trade_day=now_kst().strftime("%Y-%m-%d"),
        rung=0,
    )
    ledger_id = await _save_live_order_ledger(
        broker=broker,
        account_scope=account_scope,
        market=market,
        symbol=normalized_symbol,
        exchange=exchange,
        market_symbol=market_symbol,
        side=side,
        order_kind=order_kind,
        quantity=qty_val,
        price=price_val,
        amount=amt_val,
        currency=currency,
        order_no=str(order_no) if order_no else None,
        order_time=order_time,
        status=status,
        response_code=rt_cd,
        response_message=response_message,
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
        dt_approval_issue_id=dt_approval_issue_id,
        dt_requester_agent_id=dt_requester_agent_id,
        dt_caller_source=dt_caller_source,
        report_item_uuid=report_item_uuid,
        approval_hash=approval_hash,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
    )

    if status == "accepted":
        await publish_place_time_forecast(
            correlation_id=correlation_id,
            symbol=normalized_symbol,
            instrument_type=_LIVE_MARKET_TO_INSTRUMENT.get(market, market),
            side=side,
            target_price=target_price,
            min_hold_days=min_hold_days,
            session_label="live_place",
            created_by="auto_place_live",
            report_item_uuid=str(report_item_uuid) if report_item_uuid else None,
        )

    fill_recorded = False
    inline_outcome: dict[str, Any] | None = None

    if inline_confirm and status == "accepted":
        row = await _load_live_ledger_row(ledger_id)
        if row is not None:
            inline_outcome = await _reconcile_one_live_row(
                row, dry_run=False, allow_booking_time=True
            )
            fill_recorded = inline_outcome.get("action") == "booked"
    return {
        "success": True,
        "dry_run": False,
        "preview": dry_run_result,
        "execution": execution_result,
        "broker": broker,
        "account_scope": account_scope,
        "market": market,
        "ledger_id": ledger_id,
        "correlation_id": correlation_id,
        "order_id": str(order_no) if order_no else None,
        "broker_status": status,
        "fill_recorded": fill_recorded,
        "journal_created": bool(inline_outcome and inline_outcome.get("journal_id")),
        "inline_reconcile": inline_outcome,
        "message": (
            "Live order accepted (pending fill); run live_reconcile_orders to book fill"
            if status == "accepted" and not fill_recorded
            else (
                "Live order filled inline"
                if fill_recorded
                else f"Live order not accepted (broker_status={status})"
            )
        ),
    }


async def list_live_orders_by_report_item_uuid(
    report_item_uuid: uuid.UUID,
) -> list[dict[str, Any]]:
    """ROB-473 — live US/crypto orders linked to a report item (audit).

    ROB-554 — projects via the shared LinkedOrderView so this audit helper,
    the web bundle, and the MCP bundle share one field mapping.
    """
    from app.services.investment_reports.linked_orders import project_live_order

    async with _order_session_factory()() as db:
        rows = (
            (
                await db.execute(
                    select(LiveOrderLedger)
                    .where(LiveOrderLedger.report_item_uuid == report_item_uuid)
                    .order_by(LiveOrderLedger.id.desc())
                )
            )
            .scalars()
            .all()
        )
    return [project_live_order(r).model_dump(mode="json") for r in rows]

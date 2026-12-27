"""Trade journal and order fill database operations."""

from __future__ import annotations

import datetime
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from typing import cast as typing_cast

from sqlalchemy import Date, desc, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.db import AsyncSessionLocal
from app.core.timezone import KST, now_kst
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling.fx_pnl import (
    FX_PNL_ACCURACY_UNAVAILABLE,
    FX_RATE_SOURCE_UNAVAILABLE,
    compute_us_equity_fx_pnl,
    fx_label_error,
)
from app.mcp_server.tooling.order_validation import DefensiveTrimContext
from app.mcp_server.tooling.shared import logger
from app.mcp_server.tooling.shared import to_float as _to_float
from app.models.review import Trade
from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType

#: The calendar a ``review.trades`` row's day is read in (hk 5642).
_TRADE_DAY_TIMEZONE = "Asia/Seoul"


def _order_session_factory() -> async_sessionmaker[AsyncSession]:
    return typing_cast(
        async_sessionmaker[AsyncSession], typing_cast(object, AsyncSessionLocal)
    )


@asynccontextmanager
async def _own_or_caller_session(
    db: AsyncSession | None,
) -> AsyncIterator[AsyncSession]:
    """Yield the caller's transaction, or a fresh session when none was given.

    A caller transaction is never committed here; the caller commits its own
    outer transaction (the reconcile path commits the journal effects together
    with the delta booking and the journal progress marker).
    """
    if db is not None:
        yield db
        return
    async with _order_session_factory()() as session:
        yield session


async def _record_trade_for_fill(
    db: AsyncSession,
    *,
    symbol: str,
    instrument_type: str,
    side: str,
    price: float,
    quantity: float,
    total_amount: float,
    fee: float,
    currency: str,
    account: str,
    order_id: str | None,
    trade_day: datetime.date,
) -> int | None:
    """Insert or update the order's single trade row to its cumulative figures.

    ``review.trades`` is unique on ``(account, order_id)``, so a later fill
    delta of the same order must advance the existing row instead of being
    dropped by the unique conflict. The caller owns the transaction (this
    function never commits), which is what lets a reconcile commit the trade,
    the journal and its progress marker atomically.

    hk 5642: a broker reuses order numbers across trading days. ``trade_day``
    is the fill's own order day, which the caller must prove; the row is
    written on that day and the conflict update applies only to a row of the
    same day. A row of another day is left exactly as it is and no trade is
    recorded for this fill, so the caller gets ``None`` and flags the row for
    review; no journal points at the earlier day's trade.
    """
    day_at = datetime.datetime(
        trade_day.year, trade_day.month, trade_day.day, tzinfo=KST
    )
    stmt = (
        pg_insert(Trade)
        .values(
            trade_date=day_at,
            symbol=symbol,
            instrument_type=instrument_type,
            side=side,
            price=price,
            quantity=quantity,
            total_amount=total_amount,
            fee=fee,
            currency=currency,
            account=account,
            order_id=order_id,
        )
        .on_conflict_do_update(
            constraint="uq_review_trades_account_order",
            set_={
                "price": price,
                "quantity": quantity,
                "total_amount": total_amount,
            },
            # Compared in KST so the session timezone cannot change the answer.
            where=func.cast(func.timezone(_TRADE_DAY_TIMEZONE, Trade.trade_date), Date)
            == trade_day,
        )
        .returning(Trade.id)
    )
    result = await db.execute(stmt)
    row_id = result.scalar_one_or_none()
    return None if row_id is None else int(row_id)


async def _save_order_fill(
    symbol: str,
    instrument_type: str,
    side: str,
    price: float,
    quantity: float,
    total_amount: float,
    fee: float,
    currency: str,
    account: str,
    order_id: str | None,
    db: AsyncSession | None = None,
    trade_date: datetime.datetime | None = None,
) -> int | None:
    """Save executed order to review.trades for permanent history.

    Returns the trade ID if inserted, None if conflict (already exists).

    ``db`` is the caller's transaction: the insert is never committed here and
    a failed insert raises, so the caller's booking rolls back with it.  Without
    ``db`` a failure is logged and returns None.
    """
    if trade_date is not None and trade_date.utcoffset() is None:
        raise ValueError("trade_date must be timezone-aware")
    try:
        async with _own_or_caller_session(db) as session:
            stmt = (
                pg_insert(Trade)
                .values(
                    trade_date=trade_date or now_kst(),
                    symbol=symbol,
                    instrument_type=instrument_type,
                    side=side,
                    price=price,
                    quantity=quantity,
                    total_amount=total_amount,
                    fee=fee,
                    currency=currency,
                    account=account,
                    order_id=order_id,
                )
                .on_conflict_do_nothing(
                    constraint="uq_review_trades_account_order",
                )
            )
            result = await session.execute(stmt)
            if db is None:
                await session.commit()

            if result.inserted_primary_key and result.inserted_primary_key[0]:
                return typing_cast(int, result.inserted_primary_key[0])
            return None
    except Exception as exc:
        if db is not None:
            raise
        logger.warning("Failed to save order fill: %s", exc)
        return None


async def _advance_order_fill(
    db: AsyncSession,
    *,
    trade_id: int,
    account: str,
    symbol: str,
    side: str,
    previous_qty: Decimal,
    cumulative_qty: Decimal,
    avg_price: Decimal,
    fee: Decimal | None = None,
) -> int | None:
    """Advance the ledger-linked trade, including pre-upgrade partials.

    ``fee`` replaces the row's fee when the broker reports a cumulative one.
    """
    trade = await db.get(Trade, trade_id, with_for_update=True)
    if trade is None or (trade.account, trade.symbol, trade.side) != (
        account,
        symbol,
        side,
    ):
        return None
    # A pre-upgrade unique conflict could leave this quantity behind the
    # ledger progress. A modify can also replace the ledger's order number.
    if not 0 < Decimal(str(trade.quantity)) <= previous_qty:
        return None
    trade.quantity = float(cumulative_qty)
    trade.price = float(avg_price)
    trade.total_amount = float(cumulative_qty * avg_price)
    if fee is not None:
        trade.fee = float(fee)
    return trade.id


def _incremental_fill_price(
    *,
    booked_qty: Decimal,
    booked_avg: Decimal | None,
    cumulative_qty: Decimal,
    cumulative_avg: Decimal,
) -> Decimal | None:
    """Price of the shares a later delta adds; ``None`` when it is not positive.

    The broker reports a cumulative quantity and average, so the new shares cost
    the cumulative amount less the booked amount.  Without a booked average the
    cumulative average stands in, as in KIS KR booking.
    """
    price = cumulative_avg
    if booked_avg:
        price = (cumulative_qty * cumulative_avg - booked_qty * booked_avg) / (
            cumulative_qty - booked_qty
        )
    return price if price > 0 else None


async def _advance_trade_for_later_delta(
    db: AsyncSession,
    *,
    trade_id: int | None,
    account: str,
    symbol: str,
    side: str,
    booked_qty: Decimal,
    booked_avg: Decimal | None,
    cumulative_qty: Decimal,
    cumulative_avg: Decimal,
    fee: Decimal | None = None,
) -> tuple[Decimal | None, dict[str, Any] | None]:
    """hk 11176 — move the order's trade row on to a later fill delta.

    Returns ``(price of the new shares, None)`` after advancing the row, or
    ``(None, refusal)`` having written nothing.
    """
    price = _incremental_fill_price(
        booked_qty=booked_qty,
        booked_avg=booked_avg,
        cumulative_qty=cumulative_qty,
        cumulative_avg=cumulative_avg,
    )
    if trade_id is not None and price is None:
        return None, {
            "action": "noop_inconsistent_fill_price",
            "requires_manual_review": True,
            "reason_code": "invalid_incremental_fill_price",
            "reason": (
                f"price of the new shares is not positive: {booked_qty} @ "
                f"{booked_avg} booked, {cumulative_qty} @ {cumulative_avg} reported"
            ),
        }
    if trade_id is not None and (
        await _advance_order_fill(
            db,
            trade_id=trade_id,
            account=account,
            symbol=symbol,
            side=side,
            previous_qty=booked_qty,
            cumulative_qty=cumulative_qty,
            avg_price=cumulative_avg,
            fee=fee,
        )
        is not None
    ):
        return price, None
    return None, {
        "action": "noop_unverified_trade",
        "requires_manual_review": True,
        "reason_code": "trade_booking_conflict",
        "reason": f"trade row {trade_id} cannot take a later delta of this order",
    }


_SELL_PNL_COLUMNS = (
    "fx_pnl_krw",
    "security_pnl_usd",
    "security_pnl_krw",
    "total_pnl_krw",
)


def _sell_pnl_is_partial(close_result: dict[str, Any]) -> bool:
    """Whether the close's PnL sums cover only part of the sell.

    A lot the close could not price, or shares no lot covered, leave the sums a
    subtotal, which the ledger never stores as the order's PnL.
    """
    return (
        bool(close_result.get("fx_unavailable_journal_ids"))
        or (close_result.get("unmatched_quantity") or 0) > 0
    )


def _add_delta_sell_pnl(ledger_row: Any, close_result: dict[str, Any] | None) -> None:
    """Add a later sell delta's PnL to the ledger row, column by column.

    A column becomes NULL when the stored value or this delta's value is
    unknown, so a partial sum is never stored as the total.  A partial close
    (``_sell_pnl_is_partial``) has no value for the delta.
    """
    result = close_result or {}
    partial = _sell_pnl_is_partial(result)
    for column in _SELL_PNL_COLUMNS:
        stored = getattr(ledger_row, column)
        value = None if partial else result.get(column)
        setattr(
            ledger_row,
            column,
            None if stored is None or value is None else stored + Decimal(str(value)),
        )


async def _link_journal_to_fill(
    symbol: str,
    trade_id: int,
    account_type: str = "live",
    account: str | None = None,
    db: AsyncSession | None = None,
    *,
    journal_id: int | None = None,
) -> None:
    """Link a draft journal to a fill: draft -> active, set trade_id, recalculate hold_until.

    With ``db`` the caller commits the update and a failure raises, so the
    caller's booking rolls back with it.  Without ``db`` a failure is logged.
    """
    try:
        async with _own_or_caller_session(db) as session:
            stmt = select(TradeJournal).where(
                TradeJournal.symbol == symbol,
                TradeJournal.status == JournalStatus.draft,
                TradeJournal.account_type == account_type,
            )
            if account:
                stmt = stmt.where(TradeJournal.account == account)
            if journal_id is not None:
                stmt = stmt.where(TradeJournal.id == journal_id)

            stmt = stmt.order_by(
                desc(TradeJournal.created_at), TradeJournal.id.desc()
            ).limit(1)
            result = await session.execute(stmt)
            journal = result.scalars().first()

            if journal is None:
                return

            journal.status = JournalStatus.active
            journal.trade_id = trade_id
            if journal.min_hold_days:
                from datetime import timedelta

                journal.hold_until = now_kst() + timedelta(days=journal.min_hold_days)

            if db is None:
                await session.commit()
            logger.info(
                "Linked journal id=%s to trade id=%s for %s (account_type=%s, account=%s)",
                journal.id,
                trade_id,
                symbol,
                account_type,
                account,
            )
    except Exception as exc:
        if db is not None:
            raise
        logger.warning("Failed to link journal to fill: %s", exc)


def _validate_buy_journal_requirements(
    *,
    side: str,
    dry_run: bool,
    thesis: str | None,
    strategy: str | None,
) -> None:
    """Validate that buy orders have required journal fields when not in dry-run mode."""
    if side != "buy" or dry_run:
        return
    if not (thesis or "").strip():
        raise CallerInputError("thesis is required for buy orders when dry_run=False")
    if not (strategy or "").strip():
        raise CallerInputError("strategy is required for buy orders when dry_run=False")


async def _create_trade_journal_for_buy(
    *,
    symbol: str,
    market_type: str,
    preview: dict[str, Any],
    thesis: str,
    strategy: str,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    indicators_snapshot: dict[str, Any] | None,
    account_type: str = "live",
    account: str | None = None,
    buy_fx_rate: float | None = None,
    fx_rate_source: str | None = None,
    fx_pnl_accuracy: str | None = None,
    correlation_id: str | None = None,
    db: AsyncSession | None = None,
) -> dict[str, Any]:
    """Create a draft trade journal entry for a buy order.

    Returns a dict with journal_created, journal_id, journal_status.
    Raises on DB errors to allow caller to handle.  With ``db`` the row is only
    flushed; the caller's transaction commits it.
    """
    hold_until = (
        now_kst() + datetime.timedelta(days=min_hold_days)
        if min_hold_days and min_hold_days > 0
        else None
    )

    if account:
        account_name = account
    else:
        account_name = "upbit" if market_type == "crypto" else "kis"

    journal = TradeJournal(
        symbol=symbol,
        instrument_type=InstrumentType(market_type),
        side="buy",
        entry_price=Decimal(str(_to_float(preview.get("price"), default=0.0))),
        quantity=Decimal(str(_to_float(preview.get("quantity"), default=0.0))),
        amount=Decimal(str(_to_float(preview.get("estimated_value"), default=0.0))),
        thesis=thesis.strip(),
        strategy=strategy.strip(),
        target_price=Decimal(str(target_price)) if target_price is not None else None,
        stop_loss=Decimal(str(stop_loss)) if stop_loss is not None else None,
        min_hold_days=min_hold_days,
        hold_until=hold_until,
        indicators_snapshot=indicators_snapshot,
        notes=notes,
        account=account_name,
        account_type=account_type,
        status=JournalStatus.draft,
        buy_fx_rate=Decimal(str(buy_fx_rate)) if buy_fx_rate is not None else None,
        fx_rate_source=fx_rate_source,
        fx_pnl_accuracy=fx_pnl_accuracy,
        correlation_id=correlation_id,
    )

    if db is not None:
        db.add(journal)
        await db.flush()
    else:
        async with _order_session_factory()() as session:
            session.add(journal)
            await session.commit()
            await session.refresh(journal)

    return {
        "journal_created": True,
        "journal_id": journal.id,
        "journal_status": "draft",
    }


def _apply_sell_close_fields(
    journal: TradeJournal,
    *,
    closed_quantity: Decimal | None,
    sell_price: Decimal,
    sell_fx_rate: Decimal | None,
    fx_rate_source: str | None,
    fx_pnl_accuracy: str | None,
    exit_reason: str,
    defensive_trim_ctx: DefensiveTrimContext | None,
    exit_at: datetime.datetime | None,
) -> tuple[dict[str, Decimal] | None, bool]:
    """Stamp a lot row as sold.

    Shared by the full-lot and split-lot paths so both record the same exit
    fields: exit price/date/reason, realized PnL against the lot's own
    ``entry_price``, and the US FX PnL split. ``closed_quantity`` is the
    quantity this sell realizes — the whole lot for a full close, the consumed
    part for a split — and drives the PnL/FX weighting (``None`` for legacy
    rows without a quantity).

    Returns ``(fx_values, fx_attempted)``.
    """
    journal.status = JournalStatus.closed
    journal.exit_price = sell_price
    journal.exit_date = now_kst() if exit_at is None else exit_at
    journal.exit_reason = exit_reason
    if defensive_trim_ctx is not None:
        journal.notes = _append_defensive_trim_note(
            journal.notes,
            approval_issue_id=defensive_trim_ctx.approval_issue_id,
            requester_agent_id=defensive_trim_ctx.requester_agent_id,
        )

    pnl_pct: Decimal | None = None
    if journal.entry_price and journal.entry_price > 0:
        pnl_pct = ((sell_price - journal.entry_price) / journal.entry_price) * Decimal(
            "100"
        )
        journal.pnl_pct = pnl_pct

    if (
        closed_quantity is not None
        and journal.entry_price is not None
        and (
            journal.instrument_type == InstrumentType.equity_kr
            or (
                journal.instrument_type == InstrumentType.crypto
                and journal.symbol.startswith("KRW-")
            )
        )
    ):
        journal.total_pnl_krw = (sell_price - journal.entry_price) * closed_quantity

    # ROB-568 — US FX PnL split
    fx_attempted = (
        journal.instrument_type == InstrumentType.equity_us
        and closed_quantity is not None
        and journal.entry_price is not None
    )
    fx_values: dict[str, Decimal] | None = None
    if fx_attempted:
        journal.sell_fx_rate = sell_fx_rate
        fx_values = compute_us_equity_fx_pnl(
            buy_price=Decimal(str(journal.entry_price)),
            sell_price=sell_price,
            quantity=Decimal(str(closed_quantity)),
            buy_fx_rate=Decimal(str(journal.buy_fx_rate))
            if journal.buy_fx_rate is not None
            else None,
            sell_fx_rate=sell_fx_rate,
        )
        if fx_values is None:
            journal.fx_rate_source = FX_RATE_SOURCE_UNAVAILABLE
            journal.fx_pnl_accuracy = FX_PNL_ACCURACY_UNAVAILABLE
        else:
            journal.security_pnl_usd = fx_values["security_pnl_usd"]
            journal.security_pnl_krw = fx_values["security_pnl_krw"]
            journal.fx_pnl_krw = fx_values["fx_pnl_krw"]
            journal.total_pnl_krw = fx_values["total_pnl_krw"]
            journal.fx_rate_source = fx_rate_source
            journal.fx_pnl_accuracy = fx_pnl_accuracy

    return fx_values, fx_attempted


def _split_journal_lot(
    journal: TradeJournal, consumed_quantity: Decimal
) -> TradeJournal:
    """Build the closed row for the consumed part of a partially sold lot.

    The row carries the lot's descriptive fields (thesis/strategy/account/
    trade and correlation links, buy FX rate) so the realized part stays
    attributable, and the quantity/amount of only the consumed shares.
    """
    return TradeJournal(
        symbol=journal.symbol,
        instrument_type=journal.instrument_type,
        side=journal.side,
        entry_price=journal.entry_price,
        quantity=consumed_quantity,
        amount=(
            consumed_quantity * journal.entry_price
            if journal.entry_price is not None
            else None
        ),
        thesis=journal.thesis,
        strategy=journal.strategy,
        target_price=journal.target_price,
        stop_loss=journal.stop_loss,
        min_hold_days=journal.min_hold_days,
        hold_until=journal.hold_until,
        indicators_snapshot=journal.indicators_snapshot,
        extra_metadata=journal.extra_metadata,
        trade_id=journal.trade_id,
        paper_trade_id=journal.paper_trade_id,
        paperclip_issue_id=journal.paperclip_issue_id,
        correlation_id=journal.correlation_id,
        buy_fx_rate=journal.buy_fx_rate,
        account=journal.account,
        account_type=journal.account_type,
        notes=journal.notes,
        # The split row is part of this lot, not a new position: keep the lot's
        # entry timestamp so closed-journal readers (retro/v1 entry_at, fill
        # window lower bounds) anchor to the buy, not to the sell.
        created_at=journal.created_at,
        status=JournalStatus.closed,
    )


async def _close_journals_on_sell(
    *,
    symbol: str,
    sell_quantity: float,
    sell_price: float,
    exit_reason: str | None = None,
    account_type: str = "live",
    account: str | None = None,
    defensive_trim_ctx: DefensiveTrimContext | None = None,
    sell_fx_rate: float | None = None,
    fx_rate_source: str | None = None,
    fx_pnl_accuracy: str | None = None,
    db: AsyncSession | None = None,
    journal_created_before: datetime.datetime | None = None,
    exit_at: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Close active trade journals in FIFO order when a sell order succeeds.

    FIFO lot attribution: active journals are consumed oldest-first
    (``order_by(created_at, id)`` under ``SELECT ... FOR UPDATE`` so concurrent
    sells of the same symbol/account serialize and cannot double-consume a lot);
    the oldest active journal is closed against the sell before any newer
    averaging-down ("물타기") lot. So the realized PnL is attributed against the
    per-lot ``entry_price`` of whichever lot(s) the FIFO walk consumes, NOT the
    position's account-average cost.

    - quantity is None: close immediately (legacy/manual case), consumes nothing
    - quantity <= remaining_sell_qty: close the whole lot, decrement remaining
    - quantity > remaining_sell_qty: split the lot — the consumed part becomes a
      closed journal row and the lot stays active with the reduced quantity at
      its original ``created_at`` (so later FIFO order is unchanged)

    Returns dict with journals_closed, journals_kept, closed_ids,
    unmatched_quantity, total_pnl_pct, and realized_pnl_basis.
    ``journals_closed`` counts closed rows including split rows.
    ``unmatched_quantity`` is the sell quantity no active lot covered (``0``
    when fully matched) so a caller can tell a full close from a short one.
    ``realized_pnl_basis`` labels the PnL as ``"journal_entry"`` so callers do
    not confuse it with the account-average basis surfaced by place_order
    preview / get_holdings / get_available_capital (ROB-544).

    ``db`` is the caller's transaction: it is flushed, never committed, so the
    caller can commit the close together with its own progress marker and a
    retry can never re-close the same lot. Without ``db`` the historical
    own-session-and-commit behaviour is kept.

    ``journal_created_before`` bounds the FIFO walk to lots created at or
    before that timestamp (a ``NULL`` ``created_at`` is never eligible under
    a bound): a retried sell remainder may only consume cover that already
    existed when the sell first missed, so a lot journaled from a later buy
    is not retroactively closed against the older sell.
    """
    if exit_at is not None and (exit_at.tzinfo is None or exit_at.utcoffset() is None):
        raise ValueError("exit_at must be timezone-aware")
    sell_qty_dec = Decimal(str(sell_quantity))
    sell_price_dec = Decimal(str(sell_price))
    sell_fx_rate_dec = Decimal(str(sell_fx_rate)) if sell_fx_rate is not None else None
    remaining_qty = sell_qty_dec
    resolved_reason = (exit_reason or "").strip() or "sold_via_place_order"

    async with _own_or_caller_session(db) as session:
        stmt = select(TradeJournal).where(
            TradeJournal.symbol == symbol,
            TradeJournal.status == JournalStatus.active,
            TradeJournal.account_type == account_type,
        )
        if account:
            stmt = stmt.where(TradeJournal.account == account)
        if journal_created_before is not None:
            stmt = stmt.where(TradeJournal.created_at <= journal_created_before)

        stmt = stmt.order_by(
            TradeJournal.created_at.asc(), TradeJournal.id.asc()
        ).with_for_update()
        result = await session.execute(stmt)
        journals = list(result.scalars().all())

        closed_ids: list[int] = []
        # (closed quantity, closed row, fx values, fx attempted)
        realized: list[
            tuple[Decimal | None, TradeJournal, dict[str, Decimal] | None, bool]
        ] = []

        fx_pnl_sum = Decimal("0")
        security_pnl_usd_sum = Decimal("0")
        security_pnl_krw_sum = Decimal("0")
        total_pnl_krw_sum = Decimal("0")
        fx_buy_notional_sum = Decimal("0")
        fx_buy_weighted_sum = Decimal("0")
        fx_computed_count = 0
        fx_unavailable_journal_ids: list[int] = []

        def _close(row: TradeJournal, *, closed_quantity: Decimal | None) -> None:
            fx_values, fx_attempted = _apply_sell_close_fields(
                row,
                closed_quantity=closed_quantity,
                sell_price=sell_price_dec,
                sell_fx_rate=sell_fx_rate_dec,
                fx_rate_source=fx_rate_source,
                fx_pnl_accuracy=fx_pnl_accuracy,
                exit_reason=resolved_reason,
                defensive_trim_ctx=defensive_trim_ctx,
                exit_at=exit_at,
            )
            realized.append((closed_quantity, row, fx_values, fx_attempted))
            closed_ids.append(row.id)

        for journal in journals:
            journal_qty = journal.quantity

            if journal_qty is None:
                # Legacy/manual lot: close without consuming sell quantity.
                _close(journal, closed_quantity=None)
                continue

            if remaining_qty <= 0:
                break

            if journal_qty > remaining_qty:
                # The sell is smaller than this lot: split it. The consumed
                # part closes as its own row (so its realized PnL is recorded
                # against this lot's entry_price) and the lot keeps its
                # created_at with the reduced size, so later FIFO order is
                # unchanged.
                consumed_qty = remaining_qty
                split = _split_journal_lot(journal, consumed_qty)
                session.add(split)
                await session.flush()
                _close(split, closed_quantity=consumed_qty)
                journal.quantity = journal_qty - consumed_qty
                journal.amount = (
                    journal.quantity * journal.entry_price
                    if journal.entry_price is not None
                    else None
                )
                remaining_qty = Decimal("0")
                break

            remaining_qty -= journal_qty
            _close(journal, closed_quantity=journal_qty)

        weighted_pnl_sum = Decimal("0")
        weighted_qty_sum = Decimal("0")
        for closed_qty, closed_row, fx_values, fx_attempted in realized:
            if closed_qty and closed_qty > 0 and closed_row.pnl_pct is not None:
                weighted_pnl_sum += closed_row.pnl_pct * closed_qty
                weighted_qty_sum += closed_qty

            if not fx_attempted:
                # A US lot without an entry price is consumed but not priced.
                if (
                    closed_qty
                    and closed_row.instrument_type == InstrumentType.equity_us
                ):
                    fx_unavailable_journal_ids.append(closed_row.id)
                continue
            if fx_values is None:
                fx_unavailable_journal_ids.append(closed_row.id)
                continue
            fx_pnl_sum += fx_values["fx_pnl_krw"]
            security_pnl_usd_sum += fx_values["security_pnl_usd"]
            security_pnl_krw_sum += fx_values["security_pnl_krw"]
            total_pnl_krw_sum += fx_values["total_pnl_krw"]
            fx_buy_notional_sum += fx_values["buy_notional_usd"]
            fx_buy_weighted_sum += fx_values["buy_notional_usd"] * Decimal(
                str(closed_row.buy_fx_rate)
            )
            fx_computed_count += 1

        journals_kept = sum(
            1 for journal in journals if journal.status == JournalStatus.active
        )

        if db is None:
            await session.commit()
        else:
            # The caller's transaction commits the journal close together with
            # its progress marker, so a retry can never re-close the same lot.
            await session.flush()

    # total_pnl_pct is quantity-weighted across the FIFO-closed journals'
    # per-lot entry_price (lot basis), NOT the position account-average. The
    # realized_pnl_basis label (ROB-544) makes this explicit so downstream
    # reconcile/report consumers don't conflate it with place_order preview's
    # account-average pchs_avg_pric basis.
    total_pnl_pct = (
        float(weighted_pnl_sum / weighted_qty_sum) if weighted_qty_sum > 0 else 0.0
    )
    return {
        "journals_closed": len(closed_ids),
        "journals_kept": journals_kept,
        "closed_ids": closed_ids,
        "unmatched_quantity": remaining_qty,
        "total_pnl_pct": total_pnl_pct,
        "realized_pnl_basis": "journal_entry",
        "buy_fx_rate": float(fx_buy_weighted_sum / fx_buy_notional_sum)
        if fx_buy_notional_sum > 0
        else None,
        "sell_fx_rate": float(sell_fx_rate_dec)
        if sell_fx_rate_dec is not None
        else None,
        "fx_pnl_krw": float(fx_pnl_sum) if fx_computed_count else None,
        "security_pnl_usd": float(security_pnl_usd_sum) if fx_computed_count else None,
        "security_pnl_krw": float(security_pnl_krw_sum) if fx_computed_count else None,
        "total_pnl_krw": float(total_pnl_krw_sum) if fx_computed_count else None,
        "fx_rate_source": fx_rate_source
        if fx_computed_count
        else FX_RATE_SOURCE_UNAVAILABLE,
        "fx_pnl_accuracy": fx_pnl_accuracy
        if fx_computed_count
        else FX_PNL_ACCURACY_UNAVAILABLE,
        "fx_unavailable_journal_ids": fx_unavailable_journal_ids,
    }


def _append_journal_warning(existing: str | None, new_message: str) -> str:
    """Append a new journal warning to an existing one."""
    return new_message if not existing else f"{existing}; {new_message}"


def _append_defensive_trim_note(
    existing: str | None,
    *,
    approval_issue_id: str,
    requester_agent_id: str,
) -> str:
    line = (
        "_defensive_trim: "
        f"approval={approval_issue_id}, "
        f"caller={requester_agent_id}, "
        "bypassed_floor=avg*1.01_"
    )
    if existing and existing.strip():
        return f"{existing.rstrip()}\n\n{line}"
    return line


async def list_active_journals(
    *,
    symbol: str | None = None,
    account_type: str = "live",
    account: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List active trade journals for audit/planning."""
    async with _order_session_factory()() as db:
        stmt = select(TradeJournal).where(
            TradeJournal.status == JournalStatus.active,
            TradeJournal.account_type == account_type,
        )
        if symbol:
            stmt = stmt.where(TradeJournal.symbol == symbol)
        if account:
            stmt = stmt.where(TradeJournal.account == account)

        stmt = stmt.order_by(
            TradeJournal.created_at.desc(), TradeJournal.id.desc()
        ).limit(limit)
        result = await db.execute(stmt)
        journals = result.scalars().all()

        return [
            {
                "journal_id": j.id,
                "symbol": j.symbol,
                "instrument_type": j.instrument_type.value,
                "side": j.side,
                "entry_price": float(j.entry_price) if j.entry_price else None,
                "quantity": float(j.quantity) if j.quantity else None,
                "amount": float(j.amount) if j.amount else None,
                "status": j.status.value,
                "thesis": j.thesis,
                "strategy": j.strategy,
                "created_at": j.created_at.isoformat(),
                "buy_fx_rate": float(j.buy_fx_rate) if j.buy_fx_rate else None,
                "fx_rate_source": j.fx_rate_source,
                "fx_pnl_accuracy": j.fx_pnl_accuracy,
            }
            for j in journals
        ]


async def get_journal_entry(journal_id: int) -> dict[str, Any] | None:
    """Retrieve a single journal entry by ID."""
    async with _order_session_factory()() as db:
        journal = await db.get(TradeJournal, journal_id)
        if journal is None:
            return None

        return {
            "journal_id": journal.id,
            "symbol": journal.symbol,
            "instrument_type": journal.instrument_type.value,
            "side": journal.side,
            "entry_price": float(journal.entry_price) if journal.entry_price else None,
            "quantity": float(journal.quantity) if journal.quantity else None,
            "amount": float(journal.amount) if journal.amount else None,
            "status": journal.status.value,
            "thesis": journal.thesis,
            "strategy": journal.strategy,
            "notes": journal.notes,
            "created_at": journal.created_at.isoformat(),
            "buy_fx_rate": float(journal.buy_fx_rate) if journal.buy_fx_rate else None,
            "sell_fx_rate": float(journal.sell_fx_rate)
            if journal.sell_fx_rate
            else None,
            "fx_pnl_krw": float(journal.fx_pnl_krw) if journal.fx_pnl_krw else None,
            "security_pnl_usd": float(journal.security_pnl_usd)
            if journal.security_pnl_usd
            else None,
            "security_pnl_krw": float(journal.security_pnl_krw)
            if journal.security_pnl_krw
            else None,
            "total_pnl_krw": float(journal.total_pnl_krw)
            if journal.total_pnl_krw
            else None,
            "fx_rate_source": journal.fx_rate_source,
            "fx_pnl_accuracy": journal.fx_pnl_accuracy,
        }


async def modify_journal_entry(
    journal_id: int,
    *,
    thesis: str | None = None,
    strategy: str | None = None,
    target_price: float | None = None,
    stop_loss: float | None = None,
    notes: str | None = None,
    buy_fx_rate: float | None = None,
    sell_fx_rate: float | None = None,
    fx_rate_source: str | None = None,
    fx_pnl_accuracy: str | None = None,
) -> dict[str, Any]:
    """Update fields in an existing journal entry.

    ROB-568 — supports US FX overrides.
    """
    label_error = fx_label_error(fx_rate_source, fx_pnl_accuracy)
    if label_error is not None:
        return {"success": False, "error": label_error}

    async with _order_session_factory()() as db:
        journal = await db.get(TradeJournal, journal_id)
        if journal is None:
            return {"success": False, "error": f"Journal {journal_id} not found"}

        if thesis is not None:
            journal.thesis = thesis.strip()
        if strategy is not None:
            journal.strategy = strategy.strip()
        if target_price is not None:
            journal.target_price = Decimal(str(target_price))
        if stop_loss is not None:
            journal.stop_loss = Decimal(str(stop_loss))
        if notes is not None:
            journal.notes = notes

        # FX Overrides
        if buy_fx_rate is not None:
            journal.buy_fx_rate = Decimal(str(buy_fx_rate))
        if sell_fx_rate is not None:
            journal.sell_fx_rate = Decimal(str(sell_fx_rate))
        if fx_rate_source is not None:
            journal.fx_rate_source = fx_rate_source
        if fx_pnl_accuracy is not None:
            journal.fx_pnl_accuracy = fx_pnl_accuracy

        # If price/fx changed and it's closed US, recompute PnL
        if (
            journal.status == JournalStatus.closed
            and journal.instrument_type == InstrumentType.equity_us
        ):
            fx_values = compute_us_equity_fx_pnl(
                buy_price=journal.entry_price or Decimal("0"),
                sell_price=journal.exit_price or Decimal("0"),
                quantity=journal.quantity or Decimal("0"),
                buy_fx_rate=journal.buy_fx_rate,
                sell_fx_rate=journal.sell_fx_rate,
            )
            if fx_values:
                journal.security_pnl_usd = fx_values["security_pnl_usd"]
                journal.security_pnl_krw = fx_values["security_pnl_krw"]
                journal.fx_pnl_krw = fx_values["fx_pnl_krw"]
                journal.total_pnl_krw = fx_values["total_pnl_krw"]

        await db.commit()
        return {"success": True, "journal_id": journal.id}

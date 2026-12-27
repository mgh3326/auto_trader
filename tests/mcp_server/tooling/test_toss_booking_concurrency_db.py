"""hk 6288 — one Toss fill booking per broker fill delta (run-owned test DB).

Every pass runs on its own real session, so the ledger row lock, the re-read
under it and the single booking commit are exercised against PostgreSQL.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from app.core.db import AsyncSessionLocal, engine
from app.mcp_server.tooling import order_journal
from app.mcp_server.tooling import toss_live_ledger as mod
from app.mcp_server.tooling.fx_pnl import FxRateCapture
from app.mcp_server.tooling.toss_live_evidence import TossFillEvidence
from app.models.execution_ledger import ExecutionLedger
from app.models.review import TossLiveOrderLedger, Trade
from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType
from app.services.toss_live_order_ledger_service import TossLiveOrderLedgerService
from tests._run_owned_database import validate_run_owned_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("toss_ledger_cleanup_lock"),
]

validate_run_owned_database_url(engine.url)

# A pass that waits for the row lock instead of skipping it fails here.
NO_WAIT_SECONDS = 15


class _ProcessDied(BaseException):
    """Stands for a killed process: no handler in the kernel may catch it."""


@pytest.fixture(autouse=True)
def _quiet_side_effects():
    with (
        patch.object(mod.settings, "toss_fill_notify_enabled", False),
        patch.object(mod, "follow_committed_fills", new=AsyncMock()),
    ):
        yield


@pytest_asyncio.fixture
async def order(toss_ledger_cleanup_lock):
    """Factory for one accepted order; removes everything it booked."""
    token = uuid.uuid4().hex[:10]
    symbol = f"H6288-{token}"
    order_id = f"ord-6288-{token}"

    async def _create(
        side: str,
        market: str = "kr",
        lots: tuple = ((2, 80000), (2, 80000)),
        buy_fx: str | None = None,
    ) -> SimpleNamespace:
        async with AsyncSessionLocal() as db:
            row = await TossLiveOrderLedgerService(db).record_send(
                operation_kind="place",
                market=market,
                symbol=symbol,
                side=side,
                order_type="limit",
                time_in_force="DAY",
                quantity=Decimal("3"),
                price=Decimal("85000"),
                order_amount=None,
                currency="KRW" if market == "kr" else "USD",
                client_order_id=f"cid-6288-{token}",
                broker_order_id=order_id,
                original_order_id=None,
                status="accepted",
                broker_status=None,
                response_code="0",
                response_message=None,
                raw_response={},
                thesis="t" if side == "buy" else None,
                strategy="s" if side == "buy" else None,
                exit_reason="trim" if side == "sell" else None,
            )
        if side == "sell":
            # Default two lots of 2: selling 3 closes one and splits the other.
            async with AsyncSessionLocal() as db:
                for quantity, price, *rate in lots:
                    rate = rate[0] if rate else buy_fx
                    db.add(
                        TradeJournal(
                            symbol=symbol,
                            instrument_type=InstrumentType.equity_kr
                            if market == "kr"
                            else InstrumentType.equity_us,
                            side="buy",
                            thesis="hk 6288 lot",
                            status=JournalStatus.active,
                            entry_price=Decimal(price),
                            quantity=Decimal(quantity),
                            amount=Decimal(quantity) * Decimal(price),
                            buy_fx_rate=None if rate is None else Decimal(rate),
                            account_type="live",
                            account="toss",
                        )
                    )
                    await db.commit()
        return SimpleNamespace(
            ledger_id=row.id, symbol=symbol, order_id=order_id, side=side
        )

    try:
        yield _create
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(ExecutionLedger).where(
                    ExecutionLedger.broker_order_id == order_id
                )
            )
            await db.execute(
                delete(TossLiveOrderLedger).where(TossLiveOrderLedger.symbol == symbol)
            )
            await db.execute(delete(TradeJournal).where(TradeJournal.symbol == symbol))
            await db.execute(delete(Trade).where(Trade.order_id == order_id))
            await db.commit()


async def _scan(order_id: str) -> TossLiveOrderLedger:
    """The detached row a reconcile pass holds after its scan."""
    async with AsyncSessionLocal() as db:
        [row] = await TossLiveOrderLedgerService(db).list_open(order_id=order_id)
    return row


async def _pass(
    row: TossLiveOrderLedger,
    *,
    cum: str = "3",
    local_status: str | None = None,
    avg: str = "85000",
    fee: str = "150",
) -> dict:
    filled = cum == "3"
    evidence = TossFillEvidence(
        verdict="filled" if filled else "partial",
        local_status=local_status or ("filled" if filled else "partial"),
        broker_status="FILLED" if filled else "PARTIAL_FILLED",
        filled_qty=Decimal(cum),
        avg_price=Decimal(avg),
        commission=Decimal("100"),
        tax=Decimal("50"),
        fee_total=Decimal(fee),
        settlement_date=None,
        raw_order={"status": "FILLED", "orderId": row.broker_order_id},
        reason="test",
    )
    source = SimpleNamespace(evidence_for=AsyncMock(return_value=evidence))
    return await mod._reconcile_one_toss_row(
        row, dry_run=False, evidence_source=source, project_proposal_rungs=False
    )


async def _booked(target: SimpleNamespace) -> SimpleNamespace:
    async with AsyncSessionLocal() as db:
        ledger = await db.get(TossLiveOrderLedger, target.ledger_id)
        journals = list(
            (
                await db.execute(
                    select(TradeJournal)
                    .where(TradeJournal.symbol == target.symbol)
                    .order_by(TradeJournal.id)
                )
            )
            .scalars()
            .all()
        )
        trades = list(
            (await db.execute(select(Trade).where(Trade.order_id == target.order_id)))
            .scalars()
            .all()
        )
        fills = list(
            (
                await db.execute(
                    select(ExecutionLedger)
                    .where(ExecutionLedger.broker_order_id == target.order_id)
                    .order_by(ExecutionLedger.id)
                )
            )
            .scalars()
            .all()
        )
    closed = [j for j in journals if j.status == JournalStatus.closed]
    active = [j for j in journals if j.status == JournalStatus.active]
    return SimpleNamespace(
        ledger=ledger,
        journals=journals,
        trades=trades,
        fills=fills,
        closed_rows=len(closed),
        closed_qty=sum((j.quantity for j in closed), Decimal("0")),
        active_qty=sum((j.quantity for j in active), Decimal("0")),
    )


async def _assert_booked_exactly_once(target: SimpleNamespace) -> None:
    state = await _booked(target)
    assert state.ledger.status == "filled"
    assert state.ledger.filled_qty == Decimal("3")
    assert len(state.trades) == 1
    assert state.ledger.trade_id == state.trades[0].id
    assert [fill.filled_qty for fill in state.fills] == [Decimal("3")]
    if target.side == "buy":
        [journal] = state.journals
        assert journal.status == JournalStatus.active
        assert journal.quantity == Decimal("3")
        assert journal.trade_id == state.trades[0].id
        assert state.ledger.journal_id == journal.id
    else:
        # One FIFO close of 3: lot one whole, one split off lot two.
        assert state.closed_rows == 2
        assert state.closed_qty == Decimal("3")
        assert state.active_qty == Decimal("1")


async def _assert_nothing_booked(target: SimpleNamespace) -> None:
    state = await _booked(target)
    assert state.ledger.status == "accepted"
    assert state.ledger.filled_qty is None
    assert state.ledger.journal_id is None
    assert state.trades == []
    assert state.fills == []
    if target.side == "buy":
        assert state.journals == []
    else:
        assert state.closed_rows == 0
        assert state.active_qty == Decimal("4")


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_concurrent_passes_book_the_fill_once(order, side):
    target = await order(side)
    first_row = await _scan(target.order_id)
    second_row = await _scan(target.order_id)
    late_row = await _scan(target.order_id)
    inside, release = asyncio.Event(), asyncio.Event()
    real_upsert = mod.upsert_toss_execution_fill

    async def _held_upsert(*args, **kwargs):
        # Park the first pass mid-booking, after its journal/FIFO step.
        if not inside.is_set():
            inside.set()
            await release.wait()
        return await real_upsert(*args, **kwargs)

    with patch.object(mod, "upsert_toss_execution_fill", new=_held_upsert):
        first = asyncio.create_task(_pass(first_row))
        try:
            await asyncio.wait_for(inside.wait(), NO_WAIT_SECONDS)
            second = await asyncio.wait_for(_pass(second_row), NO_WAIT_SECONDS)
        finally:
            release.set()
        first_out = await asyncio.wait_for(first, NO_WAIT_SECONDS)

    assert first_out["action"] == "booked"
    assert second["action"] == "skipped_row_locked"
    await _assert_booked_exactly_once(target)

    # A pass still holding the pre-booking scan row books nothing: its delta
    # comes from the row re-read under the lock.
    late = await _pass(late_row)
    assert late["action"] == "noop_terminal"
    assert late["delta_qty"] == 0.0
    await _assert_booked_exactly_once(target)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_stale_scan_row_books_only_the_unbooked_delta(order, side):
    target = await order(side)
    first_row = await _scan(target.order_id)
    stale_row = await _scan(target.order_id)

    first = await _pass(first_row, cum="1")
    second = await _pass(stale_row)

    assert (first["action"], first["delta_qty"]) == ("booked", 1.0)
    assert (second["action"], second["delta_qty"]) == ("booked", 2.0)
    state = await _booked(target)
    assert state.ledger.filled_qty == Decimal("3")
    assert [fill.filled_qty for fill in state.fills] == [Decimal("1"), Decimal("2")]
    assert [trade.quantity for trade in state.trades] == [Decimal("3")]
    if side == "buy":
        assert [journal.quantity for journal in state.journals] == [1, 2]
    else:
        assert state.closed_qty == Decimal("3")
        assert state.active_qty == Decimal("1")


@pytest.mark.parametrize(
    "dies_at", ["upsert_toss_execution_fill", "update_reconcile_outcome"]
)
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_pass_that_dies_after_the_journal_step_does_not_rebook(
    order, side, dies_at
):
    target = await order(side)
    owner = (
        mod
        if dies_at == "upsert_toss_execution_fill"
        else mod.TossLiveOrderLedgerService
    )
    died = AsyncMock(side_effect=_ProcessDied())

    with patch.object(owner, dies_at, new=died):
        with pytest.raises(_ProcessDied):
            await _pass(await _scan(target.order_id))

    died.assert_awaited_once()
    await _assert_nothing_booked(target)

    replay = await _pass(await _scan(target.order_id))

    assert replay["action"] == "booked"
    await _assert_booked_exactly_once(target)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_locked_row_is_skipped_then_booked_by_the_next_pass(order, side):
    target = await order(side)
    row = await _scan(target.order_id)

    async with AsyncSessionLocal() as holder:
        await holder.execute(
            select(TossLiveOrderLedger.id)
            .where(TossLiveOrderLedger.id == target.ledger_id)
            .with_for_update()
        )
        skipped = await asyncio.wait_for(_pass(row), NO_WAIT_SECONDS)
        await holder.rollback()

    assert skipped["action"] == "skipped_row_locked"
    await _assert_nothing_booked(target)

    booked = await _pass(await _scan(target.order_id))

    assert booked["action"] == "booked"
    await _assert_booked_exactly_once(target)


async def test_older_evidence_never_moves_booked_progress_backwards(order):
    target = await order("buy")
    newer_row = await _scan(target.order_id)
    older_row = await _scan(target.order_id)
    assert (await _pass(newer_row))["action"] == "booked"

    older = await _pass(older_row, cum="1")

    assert older["action"] == "noop_stale_evidence"
    # The row moved under this pass: an ordinary race, nothing to review.
    assert "requires_manual_review" not in older
    await _assert_booked_exactly_once(target)


async def test_broker_reporting_less_than_booked_is_flagged_not_written(order):
    target = await order("buy")
    assert (await _pass(await _scan(target.order_id), cum="2"))["action"] == "booked"

    lower = await _pass(await _scan(target.order_id), cum="1")

    assert lower["action"] == "noop_stale_evidence"
    assert lower["requires_manual_review"] is True
    assert lower["reason_code"] == "evidence_contradiction"
    state = await _booked(target)
    assert state.ledger.status == "partial"
    assert state.ledger.filled_qty == Decimal("2")
    assert state.ledger.last_reconcile_error["reason_code"] == "evidence_contradiction"
    assert len(state.journals) == 1
    assert len(state.fills) == 1


@pytest.mark.parametrize(
    ("side", "fails_at"),
    [("buy", "pg_insert"), ("buy", "desc"), ("sell", "pg_insert")],
    ids=["buy-trade-insert", "buy-journal-link", "sell-trade-insert"],
)
async def test_failed_trade_or_link_write_rolls_the_whole_booking_back(
    order, side, fails_at
):
    target = await order(side)
    broken = MagicMock(side_effect=RuntimeError("write failed"))

    with patch.object(order_journal, fails_at, new=broken):
        with pytest.raises(RuntimeError, match="write failed"):
            await _pass(await _scan(target.order_id))

    broken.assert_called_once()
    await _assert_nothing_booked(target)

    assert (await _pass(await _scan(target.order_id)))["action"] == "booked"
    await _assert_booked_exactly_once(target)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_deadlock_during_booking_leaves_the_row_for_the_next_pass(order, side):
    target = await order(side)
    row = await _scan(target.order_id)

    async def _deadlocked(*args, db, **kwargs):
        # A real server error through the real driver, inside the booking.
        await db.execute(
            text("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$")
        )

    with patch.object(mod, "_save_order_fill", new=_deadlocked):
        with pytest.raises(mod.TossBookingRetryableError) as raised:
            await _pass(row)
    outcome = await mod._handle_reconcile_row_error(row, raised.value, dry_run=False)

    assert outcome["action"] == "deferred_transient_retryable"
    state = await _booked(target)
    assert state.ledger.requires_manual_review is False
    assert state.ledger.last_reconcile_error["type"] == "TossBookingRetryableError"
    await _assert_nothing_booked(target)

    assert (await _pass(await _scan(target.order_id)))["action"] == "booked"
    await _assert_booked_exactly_once(target)


async def test_older_partial_evidence_does_not_reopen_a_cancelled_row(order):
    target = await order("buy")
    assert (await _pass(await _scan(target.order_id), cum="1"))["action"] == "booked"
    older_row = await _scan(target.order_id)
    newer_row = await _scan(target.order_id)
    closed = await _pass(newer_row, cum="1", local_status="cancelled")
    assert closed["action"] == "noop_already_booked"

    older = await _pass(older_row, cum="1")

    assert older["action"] == "noop_terminal"
    state = await _booked(target)
    assert state.ledger.status == "cancelled"
    assert state.ledger.filled_qty == Decimal("1")


async def test_row_expired_by_another_pass_is_not_reopened(order):
    target = await order("buy")
    newer_row = await _scan(target.order_id)
    older_row = await _scan(target.order_id)
    expired = await _pass(newer_row, cum="1", local_status="expired")
    assert expired["action"] == "booked"

    older = await _pass(older_row, cum="1")

    assert older["action"] == "noop_terminal"
    state = await _booked(target)
    assert state.ledger.status == "expired"
    assert state.ledger.filled_qty == Decimal("1")
    assert len(state.journals) == 1
    assert len(state.fills) == 1


async def _book_first_share(target: SimpleNamespace, avg: str) -> TossLiveOrderLedger:
    """Book 1 share and return the row a later pass scans."""
    out = await _pass(await _scan(target.order_id), cum="1", avg=avg)
    assert out["action"] == "booked"
    return await _scan(target.order_id)


async def _snapshot(target: SimpleNamespace) -> tuple:
    state = await _booked(target)
    ledger = state.ledger
    return (
        (ledger.status, ledger.filled_qty, ledger.avg_fill_price),
        (ledger.trade_id, ledger.journal_id, ledger.reconciled_at),
        [
            (t.id, t.symbol, t.quantity, t.price, t.total_amount, t.fee)
            for t in state.trades
        ],
        [
            (j.id, j.status, j.quantity, j.entry_price, j.exit_price)
            for j in state.journals
        ],
        [(f.id, f.filled_qty, f.filled_price) for f in state.fills],
    )


async def test_later_buy_delta_advances_the_trade_and_adds_a_lot(order):
    target = await order("buy")
    partial = await _book_first_share(target, "80000")
    # A newer draft of the same symbol must not be linked to the new lot.
    async with AsyncSessionLocal() as db:
        unrelated = TradeJournal(
            symbol=target.symbol,
            instrument_type=InstrumentType.equity_kr,
            side="buy",
            thesis="unrelated draft",
            status=JournalStatus.draft,
            account_type="live",
            account="toss",
            created_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.add(unrelated)
        await db.commit()

    out = await _pass(partial, avg="90000", fee="450")

    assert out["action"] == "booked"
    state = await _booked(target)
    [trade] = state.trades
    assert (trade.quantity, trade.price, trade.total_amount, trade.fee) == (
        3,
        90000,
        270000,
        450,
    )
    lots = [j for j in state.journals if j.id != unrelated.id]
    assert [(j.quantity, j.entry_price, j.status, j.trade_id) for j in lots] == [
        (1, 80000, JournalStatus.active, trade.id),
        (2, 95000, JournalStatus.active, trade.id),
    ]
    [draft] = [j for j in state.journals if j.id == unrelated.id]
    assert (draft.status, draft.trade_id) == (JournalStatus.draft, None)
    assert (state.ledger.trade_id, state.ledger.journal_id) == (trade.id, lots[0].id)
    assert (state.ledger.filled_qty, state.ledger.avg_fill_price) == (3, 90000)

    # Replaying the same cumulative evidence books nothing.
    booked = await _snapshot(target)
    assert (await _pass(partial, avg="90000", fee="450"))["action"] == "noop_terminal"
    assert (await _snapshot(target))[2:] == booked[2:]


async def test_later_sell_delta_closes_its_own_shares_at_its_own_price(order):
    target = await order("sell", lots=((1, 90000), (5, 80000)))
    partial = await _book_first_share(target, "100000")

    out = await _pass(partial, avg="110000", fee="450")

    assert out["action"] == "booked"
    state = await _booked(target)
    [trade] = state.trades
    assert (trade.quantity, trade.price, trade.total_amount, trade.fee) == (
        3,
        110000,
        330000,
        450,
    )
    closed = sorted(
        (j.quantity, j.exit_price)
        for j in state.journals
        if j.status == JournalStatus.closed
    )
    assert closed == [(1, 100000), (2, 115000)]
    assert state.active_qty == 3

    booked = await _snapshot(target)
    again = await _pass(partial, avg="110000", fee="450")
    assert again["action"] == "noop_terminal"
    assert (await _snapshot(target))[2:] == booked[2:]


_PNL_COLUMNS = ("security_pnl_usd", "security_pnl_krw", "fx_pnl_krw", "total_pnl_krw")


_NO_PNL = (None, None, None, None)
# 1 @ 100 of the 90 lot, bought at 1000 and sold at 1100.
_FIRST_PART_PNL = (10, 11000, 9000, 20000)


def _pnl(ledger: TossLiveOrderLedger) -> tuple:
    return tuple(getattr(ledger, column) for column in _PNL_COLUMNS)


def _fx_captures(rates: tuple) -> list[FxRateCapture]:
    return [
        FxRateCapture(None, "unavailable", "unavailable")
        if rate is None
        else FxRateCapture(Decimal(rate), "reconcile_spot", "approximate")
        for rate in rates
    ]


@pytest.mark.parametrize(
    ("rates", "first", "expected"),
    [
        # 1 @ 100 of the 90 lot, then 2 @ 115 of the 80 lot, bought at 1000.
        (("1100", "1200"), _FIRST_PART_PNL, (80, 95000, 41000, 136000)),
        ((None, "1200"), _NO_PNL, _NO_PNL),
        (("1100", None), _FIRST_PART_PNL, _NO_PNL),
    ],
    ids=["both", "first-without-fx", "second-without-fx"],
)
async def test_us_sell_pnl_columns_sum_both_parts(order, rates, first, expected):
    captures = _fx_captures(rates)
    target = await order("sell", market="us", lots=((1, 90), (5, 80)), buy_fx="1000")

    with patch.object(
        mod, "capture_reconcile_spot_fx", new=AsyncMock(side_effect=captures)
    ):
        partial = await _book_first_share(target, "100")
        assert _pnl(partial) == first
        out = await _pass(partial, avg="110")

    assert out["action"] == "booked"
    assert _pnl((await _booked(target)).ledger) == expected


@pytest.mark.parametrize(
    ("lots", "closed"),
    [
        # The first 2 shares use one lot with buy FX and one without.
        (((1, 90, "1000"), (1, 90, None), (5, 80, "1000")), [(1, 100), (1, 100)]),
        # The first 2 shares find a lot for only one of them.
        (((1, 90, "1000"),), [(1, 100)]),
    ],
    ids=["lot-without-fx", "unmatched"],
)
async def test_us_partial_first_sell_stores_no_pnl(order, lots, closed):
    target = await order("sell", market="us", lots=lots)

    with patch.object(
        mod,
        "capture_reconcile_spot_fx",
        new=AsyncMock(side_effect=_fx_captures(("1100", "1200"))),
    ):
        first = await _pass(await _scan(target.order_id), cum="2", avg="100")
        assert first["action"] == "booked"
        state = await _booked(target)
        assert _pnl(state.ledger) == _NO_PNL
        assert state.ledger.sell_fx_rate == 1100
        assert closed == sorted(
            (j.quantity, j.exit_price)
            for j in state.journals
            if j.status == JournalStatus.closed
        )

        # The second part, priced or not, cannot complete the order's PnL.
        out = await _pass(await _scan(target.order_id), avg="110")

    assert out["action"] == "booked"
    ledger = (await _booked(target)).ledger
    assert ledger.filled_qty == 3
    assert _pnl(ledger) == _NO_PNL


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    ("damage", "action", "reason_code"),
    [
        ("no_trade_id", "noop_unverified_trade", "trade_booking_conflict"),
        ("other_symbol", "noop_unverified_trade", "trade_booking_conflict"),
        (
            "bad_price",
            "noop_inconsistent_fill_price",
            "invalid_incremental_fill_price",
        ),
    ],
)
async def test_refused_later_delta_changes_only_the_reason(
    order, side, damage, action, reason_code
):
    target = await order(side)
    partial = await _book_first_share(target, "80000")
    async with AsyncSessionLocal() as db:
        ledger = await db.get(TossLiveOrderLedger, target.ledger_id)
        if damage == "no_trade_id":
            ledger.trade_id = None
        elif damage == "other_symbol":
            trade = await db.get(Trade, ledger.trade_id)
            trade.symbol = f"{target.symbol}-X"
        else:
            # 3 @ 90000 less 1 @ 900000 leaves the new shares a negative price.
            ledger.avg_fill_price = Decimal("900000")
        await db.commit()
    before = await _snapshot(target)

    out = await _pass(partial, avg="90000", fee="450")

    assert out["action"] == action
    assert out["requires_manual_review"] is True
    assert await _snapshot(target) == before
    ledger = (await _booked(target)).ledger
    assert ledger.last_reconcile_error["reason_code"] == reason_code


@pytest.mark.parametrize(
    "dies_at", ["upsert_toss_execution_fill", "update_reconcile_outcome"]
)
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_failure_after_the_trade_advanced_rolls_it_back(order, side, dies_at):
    target = await order(side)
    partial = await _book_first_share(target, "80000")
    before = await _snapshot(target)
    owner = (
        mod
        if dies_at == "upsert_toss_execution_fill"
        else mod.TossLiveOrderLedgerService
    )

    with patch.object(owner, dies_at, new=AsyncMock(side_effect=_ProcessDied())):
        with pytest.raises(_ProcessDied):
            await _pass(partial, avg="90000", fee="450")

    assert await _snapshot(target) == before
    assert (await _pass(partial, avg="90000", fee="450"))["action"] == "booked"
    assert [t.quantity for t in (await _booked(target)).trades] == [3]

"""hk 11167 — independent PostgreSQL sessions exercise the live booking lock."""

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from app.core.db import AsyncSessionLocal, engine
from app.mcp_server.tooling import live_order_ledger as live
from app.mcp_server.tooling.fx_pnl import FxRateCapture
from app.models.review import LiveOrderLedger, Trade
from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType
from app.services.brokers.kis.mock_scalping_exec.fill_evidence import (
    FillEvidence,
    FillVerdict,
)
from app.services.execution_ledger.recorded_fills import OrderFillFacts
from app.services.order_proposals import OrderProposalsService
from app.services.order_proposals.resting_sweep_service import (
    RestingRungSweepService,
)
from app.services.order_proposals.service import RungInput
from tests._run_owned_database import validate_run_owned_database_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
validate_run_owned_database_url(engine.url)

# The ``order`` fixture stubs the rung projection; one test puts it back.
_CONVERGE_PROPOSAL_RUNG = live._converge_proposal_rung


@pytest_asyncio.fixture
async def order(monkeypatch):
    symbol = f"H11167-{uuid.uuid4().hex[:10]}"
    adapter = SimpleNamespace(fetch_evidence=AsyncMock())
    monkeypatch.setattr(live, "get_evidence_adapter", lambda broker: adapter)
    monkeypatch.setattr(live, "capture_reconcile_spot_fx", AsyncMock(return_value=None))
    monkeypatch.setattr(live, "_converge_proposal_rung", AsyncMock(return_value=None))

    async def facts(db, *, broker_quantity, **kwargs):
        return OrderFillFacts(broker_quantity, datetime.now(UTC), Decimal("5")), None

    monkeypatch.setattr(live, "load_order_fill_facts", facts)

    async def seed(broker="upbit", side="sell", lots=((1, 90), (1, 90)), buy_fx=None):
        us = broker == "kis"
        row = LiveOrderLedger(
            trade_date=datetime.now(UTC),
            broker=broker,
            account_scope=f"{broker}_live",
            market="us" if us else "crypto",
            symbol=symbol,
            side=side,
            order_kind="limit",
            quantity=Decimal(1),
            price=Decimal(100),
            currency="USD" if us else "KRW",
            order_no=uuid.uuid4().hex,
            status="accepted",
            lifecycle_state="accepted",
        )
        async with AsyncSessionLocal() as db:
            db.add(row)
            if side == "sell":
                # Enough lots for a duplicate close to leave visible damage.
                for quantity, price, *rate in lots:
                    rate = rate[0] if rate else buy_fx
                    db.add(
                        TradeJournal(
                            symbol=symbol,
                            instrument_type=InstrumentType.equity_us
                            if us
                            else InstrumentType.crypto,
                            side="buy",
                            status=JournalStatus.active,
                            entry_price=Decimal(price),
                            quantity=Decimal(quantity),
                            amount=Decimal(quantity) * Decimal(price),
                            buy_fx_rate=None if rate is None else Decimal(rate),
                            thesis="hk 11167",
                            account=broker,
                            account_type="live",
                        )
                    )
            await db.commit()
        return row

    async def reconcile(
        scan,
        quantity="1",
        verdict=FillVerdict.FILLED,
        avg="100",
        dry_run=False,
        cancelled=False,
        paid_fee=None,
    ):
        adapter.fetch_evidence.return_value = FillEvidence(
            verdict,
            Decimal(quantity),
            Decimal(avg),
            None,
            verdict.value,
            "",
            order_cancelled=cancelled,
            paid_fee=None if paid_fee is None else Decimal(paid_fee),
        )
        result = await live._reconcile_one_live_row(scan, dry_run=dry_run)
        return result["action"]

    try:
        yield seed, reconcile
    finally:
        async with AsyncSessionLocal() as db:
            for model in (LiveOrderLedger, TradeJournal, Trade):
                # One test renames a trade to another symbol under this prefix.
                await db.execute(delete(model).where(model.symbol.startswith(symbol)))
            await db.commit()


async def state(scan):
    async with AsyncSessionLocal() as db:
        row = await db.get(LiveOrderLedger, scan.id)
        trades = (
            await db.scalars(select(Trade).where(Trade.order_id == scan.order_no))
        ).all()
        lots = (
            await db.scalars(
                select(TradeJournal).where(TradeJournal.symbol == scan.symbol)
            )
        ).all()
    return row, trades, lots


async def assert_clean(scan):
    row, trades, lots = await state(scan)
    assert row.status == row.lifecycle_state == "accepted"
    assert row.filled_qty is row.trade_id is row.journal_id is row.reconciled_at is None
    assert row.last_reconcile_detail is None
    assert not trades
    assert len(lots) == (2 if scan.side == "sell" else 0)
    assert all(lot.status == JournalStatus.active and lot.quantity == 1 for lot in lots)


async def assert_once(scan):
    row, trades, lots = await state(scan)
    assert row.status == row.lifecycle_state == "filled"
    [trade] = trades
    assert row.filled_qty == trade.quantity == 1
    assert trade.id == row.trade_id
    if scan.side == "buy":
        [lot] = lots
        assert lot.status == JournalStatus.active and lot.quantity == 1
        assert lot.trade_id == trade.id and lot.id == row.journal_id
    else:
        assert len(lots) == 2
        assert {lot.status for lot in lots} == {
            JournalStatus.active,
            JournalStatus.closed,
        }
        assert all(lot.quantity == 1 for lot in lots)


@pytest.mark.parametrize(
    "broker,side", [("upbit", "sell"), ("upbit", "buy"), ("kis", "sell")]
)
async def test_concurrent_and_late_passes_book_once(order, broker, side):
    seed, reconcile = order
    scan = await seed(broker, side)
    second = await live._load_live_ledger_row(scan.id)
    inside, release = asyncio.Event(), asyncio.Event()
    write = live._update_live_ledger_outcome

    async def pause_after_journal(**kwargs):
        inside.set()
        await release.wait()
        await write(**kwargs)

    with patch.object(live, "_update_live_ledger_outcome", pause_after_journal):
        first = asyncio.create_task(reconcile(scan))
        try:
            await asyncio.wait_for(inside.wait(), 15)
            assert await asyncio.wait_for(reconcile(second), 15) == "skipped_row_locked"
        finally:
            release.set()
            await asyncio.wait_for(first, 15)
    assert first.result() == "booked"
    assert await reconcile(second, verdict=FillVerdict.PARTIAL) == "noop_terminal"
    await assert_once(scan)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_skip_then_retry_after_unlock(order, side):
    seed, reconcile = order
    scan = await seed(side=side)
    async with AsyncSessionLocal() as holder:
        await holder.get(LiveOrderLedger, scan.id, with_for_update=True)
        assert await asyncio.wait_for(reconcile(scan), 15) == "skipped_row_locked"
        await holder.rollback()
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)


async def test_old_snapshot_and_broker_contradiction(order):
    seed, reconcile = order
    scan = await seed()
    assert await reconcile(scan, verdict=FillVerdict.PARTIAL) == "booked"
    assert await reconcile(scan, "0.5", FillVerdict.PARTIAL) == "noop_stale_evidence"
    current, _, _ = await state(scan)
    assert current.status == "partial" and current.filled_qty == 1
    assert current.last_reconcile_detail is None
    assert await reconcile(current, "0.5", FillVerdict.PARTIAL) == "noop_stale_evidence"
    flagged, _, _ = await state(scan)
    assert flagged.last_reconcile_detail["reason_code"] == "evidence_contradiction"
    assert flagged.status == "partial" and flagged.filled_qty == 1
    assert flagged.reconciled_at == current.reconciled_at
    assert await reconcile(scan) == "noop_already_booked"
    await assert_once(scan)


class ProcessDied(BaseException):
    """Bypass ordinary exception handlers after journal writes."""


@pytest.mark.parametrize(
    "side,step,error",
    [
        ("buy", "_save_order_fill", RuntimeError),
        ("buy", "_link_journal_to_fill", RuntimeError),
        ("buy", "_update_live_ledger_outcome", RuntimeError),
        ("sell", "_update_live_ledger_outcome", RuntimeError),
        ("sell", "_update_live_ledger_outcome", ProcessDied),
        ("buy", "_update_live_ledger_outcome", ProcessDied),
    ],
)
async def test_failure_rolls_back_before_replay(order, side, step, error):
    seed, reconcile = order
    scan = await seed(side=side)
    real = getattr(live, step)

    async def fail(**kwargs):
        if step in ("_save_order_fill", "_link_journal_to_fill"):
            # Fail inside the helper, exercising its caller-session error path.
            with patch.object(
                kwargs["db"], "execute", side_effect=error("interrupted")
            ):
                await real(**kwargs)
            pytest.fail("booking helper swallowed the write error")
        await real(**kwargs)
        await kwargs["db"].flush()
        raise error("interrupted")

    with patch.object(live, step, fail), pytest.raises(error, match="interrupted"):
        await reconcile(scan)
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)


async def test_deadlock_after_close_is_retryable(order):
    seed, reconcile = order
    scan = await seed()

    async def deadlock(*, db, **kwargs):
        await db.execute(
            text("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$")
        )

    with patch.object(live, "_update_live_ledger_outcome", deadlock):
        assert await reconcile(scan) == "deferred_transient_retryable"
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)


async def book_first_share(reconcile, scan):
    """Book 1 @ 100 as a partial fill and return the row a later pass scans."""
    assert await reconcile(scan, "1", FillVerdict.PARTIAL) == "booked"
    row, _, _ = await state(scan)
    return row


async def snapshot(scan):
    row, trades, lots = await state(scan)
    return (
        (row.status, row.lifecycle_state, row.filled_qty, row.avg_fill_price),
        (row.trade_id, row.journal_id, row.reconciled_at),
        [(t.id, t.symbol, t.quantity, t.price, t.total_amount, t.fee) for t in trades],
        sorted(
            (lot.id, lot.status, lot.quantity, lot.entry_price, lot.exit_price)
            for lot in lots
        ),
    )


@pytest.mark.parametrize("broker", ["upbit", "kis"])
async def test_later_buy_delta_advances_the_trade_and_adds_a_lot(order, broker):
    seed, reconcile = order
    scan = await seed(broker, "buy")
    partial = await book_first_share(reconcile, scan)

    assert await reconcile(partial, "3", avg="110") == "booked"

    row, [trade], lots = await state(scan)
    assert (trade.quantity, trade.price, trade.total_amount) == (3, 110, 330)
    # The first booking's fee stays.
    assert trade.fee == (5 if broker == "upbit" else 0)
    first, second = sorted(lots, key=lambda lot: lot.id)
    assert [
        (lot.quantity, lot.entry_price, lot.status, lot.trade_id)
        for lot in (first, second)
    ] == [
        (1, 100, JournalStatus.active, trade.id),
        (2, 115, JournalStatus.active, trade.id),
    ]
    assert (row.trade_id, row.journal_id) == (trade.id, first.id)
    assert (row.status, row.filled_qty, row.avg_fill_price) == ("filled", 3, 110)

    # Replaying the same cumulative evidence books nothing.
    booked = await snapshot(scan)
    assert await reconcile(partial, "3", avg="110") == "noop_terminal"
    assert await reconcile(row, "3", avg="110") == "noop_already_booked"
    replayed = await snapshot(scan)
    assert replayed[2:] == booked[2:]


@pytest.mark.parametrize("broker", ["upbit", "kis"])
async def test_later_sell_delta_closes_its_own_shares_at_its_own_price(order, broker):
    seed, reconcile = order
    scan = await seed(broker, "sell", lots=((1, 90), (5, 80)))
    partial = await book_first_share(reconcile, scan)

    assert await reconcile(partial, "3", avg="110") == "booked"

    row, [trade], lots = await state(scan)
    assert (trade.quantity, trade.price, trade.total_amount) == (3, 110, 330)
    closed = sorted(
        (lot.quantity, lot.exit_price)
        for lot in lots
        if lot.status == JournalStatus.closed
    )
    assert closed == [(1, 100), (2, 115)]
    assert [lot.quantity for lot in lots if lot.status == JournalStatus.active] == [3]
    assert (row.status, row.filled_qty, row.trade_id) == ("filled", 3, trade.id)

    booked = await snapshot(scan)
    assert await reconcile(partial, "3", avg="110") == "noop_terminal"
    assert (await snapshot(scan))[2:] == booked[2:]


_PNL_COLUMNS = ("security_pnl_usd", "security_pnl_krw", "fx_pnl_krw", "total_pnl_krw")


_NO_PNL = (None, None, None, None)
# 1 @ 100 of the 90 lot, bought at 1000 and sold at 1100.
_FIRST_PART_PNL = (10, 11000, 9000, 20000)


def pnl(row):
    return tuple(getattr(row, column) for column in _PNL_COLUMNS)


def fx_captures(rates):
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
async def test_us_sell_pnl_columns_sum_both_parts(
    order, monkeypatch, rates, first, expected
):
    seed, reconcile = order
    monkeypatch.setattr(
        live, "capture_reconcile_spot_fx", AsyncMock(side_effect=fx_captures(rates))
    )
    scan = await seed("kis", "sell", lots=((1, 90), (5, 80)), buy_fx="1000")
    partial = await book_first_share(reconcile, scan)
    assert pnl(partial) == first

    assert await reconcile(partial, "3", avg="110") == "booked"

    row, _, _ = await state(scan)
    assert pnl(row) == expected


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
async def test_us_partial_first_sell_stores_no_pnl(order, monkeypatch, lots, closed):
    seed, reconcile = order
    monkeypatch.setattr(
        live,
        "capture_reconcile_spot_fx",
        AsyncMock(side_effect=fx_captures(("1100", "1200"))),
    )
    scan = await seed("kis", "sell", lots=lots)

    assert await reconcile(scan, "2", FillVerdict.PARTIAL) == "booked"

    partial, _, journals = await state(scan)
    assert pnl(partial) == _NO_PNL
    assert partial.sell_fx_rate == 1100
    assert closed == sorted(
        (lot.quantity, lot.exit_price)
        for lot in journals
        if lot.status == JournalStatus.closed
    )

    # The second part, priced or not, cannot complete the order's PnL.
    assert await reconcile(partial, "3", avg="110") == "booked"
    row, _, _ = await state(scan)
    assert row.filled_qty == 3
    assert pnl(row) == _NO_PNL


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
    seed, reconcile = order
    scan = await seed("upbit", side, lots=((1, 90), (5, 80)))
    partial = await book_first_share(reconcile, scan)
    async with AsyncSessionLocal() as db:
        row = await db.get(LiveOrderLedger, scan.id)
        if damage == "no_trade_id":
            row.trade_id = None
        elif damage == "other_symbol":
            trade = await db.get(Trade, row.trade_id)
            trade.symbol = f"{scan.symbol}-X"
        else:
            # 3 @ 110 less 1 @ 1000 leaves the new shares a negative price.
            row.avg_fill_price = Decimal(1000)
        await db.commit()
    before = await snapshot(scan)

    assert await reconcile(partial, "3", avg="110") == action

    assert await snapshot(scan) == before
    row, _, _ = await state(scan)
    assert row.last_reconcile_detail["reason_code"] == reason_code


async def resting_rung(scan, correlation_id=None):
    """Commit a proposal whose resting rung is this order."""
    now = datetime.now(UTC)
    us = scan.market == "us"
    async with AsyncSessionLocal() as db:
        service = OrderProposalsService(db)
        group = await service.create_proposal(
            symbol=scan.symbol,
            market="equity_us" if us else "crypto",
            account_mode="kis_live" if us else "upbit",
            side="buy",
            order_type="limit",
            proposer="hk 11180",
            rungs=[RungInput(0, "buy", Decimal(3), Decimal(110), None)],
            now=now,
        )
        proposal_id = group.proposal_id
        for new_state in ("revalidating", "approved", "submitting"):
            await service.transition_rung(proposal_id, 0, new_state=new_state)
        await service.record_resting(
            proposal_id,
            0,
            broker_order_id=scan.order_no,
            correlation_id=correlation_id or f"corr-{scan.order_no}",
            idempotency_key=f"idem-{scan.order_no}",
            approval_hash_digest=f"digest-{scan.order_no}",
            now=now,
        )
        await db.commit()

    async def read():
        async with AsyncSessionLocal() as db:
            _, [rung] = await OrderProposalsService(db).get_proposal(proposal_id)
            return rung.state, rung.filled_qty

    return read


@pytest.mark.parametrize("broker", ["upbit", "kis"])
@pytest.mark.parametrize(
    ("damage", "action"),
    [
        ("no_trade_id", "noop_unverified_trade"),
        ("bad_price", "noop_inconsistent_fill_price"),
    ],
)
async def test_refused_later_delta_still_moves_the_rung(
    order, monkeypatch, broker, damage, action
):
    seed, reconcile = order
    monkeypatch.setattr(live, "_converge_proposal_rung", _CONVERGE_PROPOSAL_RUNG)
    scan = await seed(broker, "buy")
    rung = await resting_rung(scan)
    await book_first_share(reconcile, scan)
    assert await rung() == ("partially_filled", 1)
    async with AsyncSessionLocal() as db:
        row = await db.get(LiveOrderLedger, scan.id)
        if damage == "no_trade_id":
            row.trade_id = None
        else:
            # 3 @ 110 less 1 @ 1000 leaves the new shares a negative price.
            row.avg_fill_price = Decimal(1000)
        await db.commit()
    partial, _, _ = await state(scan)
    before = await snapshot(scan)

    await reconcile(partial, "3", avg="110", dry_run=True)
    assert await rung() == ("partially_filled", 1)

    assert await reconcile(partial, "3", avg="110") == action

    assert await rung() == ("filled", 3)
    assert await snapshot(scan) == before


@pytest.mark.parametrize(
    ("side", "step"),
    [
        ("buy", "_create_trade_journal_for_buy"),
        ("buy", "_update_live_ledger_outcome"),
        ("sell", "_close_journals_on_sell"),
        ("sell", "_update_live_ledger_outcome"),
    ],
)
async def test_failure_after_the_trade_advanced_rolls_it_back(order, side, step):
    seed, reconcile = order
    scan = await seed("upbit", side, lots=((1, 90), (5, 80)))
    partial = await book_first_share(reconcile, scan)
    before = await snapshot(scan)

    async def fail(**kwargs):
        await kwargs["db"].flush()
        raise RuntimeError("interrupted")

    with (
        patch.object(live, step, fail),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        await reconcile(partial, "3", avg="110")

    assert await snapshot(scan) == before
    assert await reconcile(partial, "3", avg="110") == "booked"
    _, [trade], _ = await state(scan)
    assert trade.quantity == 3


# hk 11194 — a partly filled order the broker then cancelled.
_CANCELLED = {"verdict": FillVerdict.PARTIAL, "cancelled": True}


async def booked_values(scan):
    """The trade, journal and PnL values a status change must not move."""
    row, trades, lots = await state(scan)
    return (
        (row.filled_qty, row.avg_fill_price, row.trade_id, row.journal_id),
        pnl(row),
        [(t.id, t.quantity, t.price, t.total_amount, t.fee) for t in trades],
        sorted(
            (lot.id, lot.status, lot.quantity, lot.exit_price, lot.pnl_pct)
            for lot in lots
        ),
    )


async def is_listed_open(scan):
    rows = await live._list_open_live_ledger_rows(
        market=None, broker=None, symbol=scan.symbol, order_no=None, limit=10
    )
    return [row.id for row in rows] == [scan.id]


async def test_cancelled_partial_sell_is_booked_once_and_closed(order):
    seed, reconcile = order
    scan = await seed()

    assert await reconcile(scan, "0.4", **_CANCELLED) == "booked"

    row, [trade], lots = await state(scan)
    assert row.status == row.lifecycle_state == "cancelled"
    assert (row.filled_qty, row.avg_fill_price) == (Decimal("0.4"), 100)
    assert (row.trade_id, trade.quantity, trade.price) == (
        trade.id,
        Decimal("0.4"),
        100,
    )
    [closed] = [lot for lot in lots if lot.status == JournalStatus.closed]
    assert (closed.quantity, closed.exit_price) == (Decimal("0.4"), 100)
    assert closed.pnl_pct is not None
    assert not await is_listed_open(scan)

    # A pass that scanned the row while it was open changes nothing.
    booked = await snapshot(scan)
    assert await reconcile(scan, "0.4", **_CANCELLED) == "noop_terminal"
    assert await snapshot(scan) == booked


async def test_cancel_after_a_partial_booking_only_closes_the_row(order):
    seed, reconcile = order
    scan = await seed()
    assert await reconcile(scan, "0.4", FillVerdict.PARTIAL) == "booked"
    partial, _, _ = await state(scan)
    assert partial.status == "partial" and await is_listed_open(scan)
    before, values = await snapshot(scan), await booked_values(scan)

    action = await reconcile(partial, "0.4", dry_run=True, avg="105", **_CANCELLED)
    assert action == "would_mark_cancelled"
    assert await snapshot(scan) == before

    action = await reconcile(partial, "0.4", avg="105", **_CANCELLED)
    assert action == "marked_cancelled"

    row, _, _ = await state(scan)
    assert row.status == row.lifecycle_state == "cancelled"
    assert await booked_values(scan) == values
    assert not await is_listed_open(scan)


async def test_later_delta_stores_the_cumulative_paid_fee(order):
    seed, reconcile = order
    scan = await seed("upbit", "buy")
    partial = await book_first_share(reconcile, scan)

    assert await reconcile(partial, "3", avg="110", paid_fee="12") == "booked"

    _, [trade], _ = await state(scan)
    assert (trade.quantity, trade.fee) == (3, 12)


@pytest.mark.parametrize(
    ("booked_first", "cumulative", "action", "filled"),
    [
        (False, "1", "booked", 1),
        (True, "1", "marked_cancelled", 1),
        (True, "2", "booked", 2),
    ],
    ids=["from-resting", "nothing-new", "with-a-new-fill"],
)
async def test_cancel_ends_the_rung_with_its_filled_quantity(
    order, monkeypatch, booked_first, cumulative, action, filled
):
    seed, reconcile = order
    monkeypatch.setattr(live, "_converge_proposal_rung", _CONVERGE_PROPOSAL_RUNG)
    scan = await seed("upbit", "buy")
    rung = await resting_rung(scan)
    row = scan
    if booked_first:
        row = await book_first_share(reconcile, scan)
        assert await rung() == ("partially_filled", 1)
    else:
        assert await rung() == ("resting", None)

    assert await reconcile(row, cumulative, avg="110", **_CANCELLED) == action

    assert await rung() == ("cancelled", filled)


@pytest.mark.parametrize("booked_first", [False, True], ids=["resting", "partial"])
async def test_sweep_repairs_a_lost_cancel_projection(order, booked_first):
    seed, reconcile = order
    scan = await seed("upbit", "buy")
    rung = await resting_rung(scan)
    row = scan
    if booked_first:
        row = await book_first_share(reconcile, scan)
        async with AsyncSessionLocal() as db:
            await OrderProposalsService(db).record_fill_evidence(
                correlation_id=None,
                broker_order_id=scan.order_no,
                filled_qty=Decimal(1),
                terminal_state="partially_filled",
                now=datetime.now(UTC),
            )
            await db.commit()

    # The ``order`` fixture stubs the projection, as a failed one would leave it.
    assert await reconcile(row, "2", avg="110", **_CANCELLED) == "booked"
    assert await rung() == (
        ("partially_filled", 1) if booked_first else ("resting", None)
    )

    async with AsyncSessionLocal() as db:
        await RestingRungSweepService(db).apply(
            now=datetime.now(UTC), dry_run=False, confirm=True
        )
        await db.commit()

    assert await rung() == ("cancelled", 2)


async def test_replayed_cancel_leaves_a_replacement_order_resting(order, monkeypatch):
    seed, reconcile = order
    monkeypatch.setattr(live, "_converge_proposal_rung", _CONVERGE_PROPOSAL_RUNG)
    scan = await seed("upbit", "buy")
    shared = f"corr-{scan.order_no}"
    async with AsyncSessionLocal() as db:
        row = await db.get(LiveOrderLedger, scan.id)
        row.correlation_id = shared
        await db.commit()
    scan, _, _ = await state(scan)
    first = await resting_rung(scan)
    async with AsyncSessionLocal() as db:
        await OrderProposalsService(db).record_fill_evidence(
            correlation_id=None,
            broker_order_id=scan.order_no,
            terminal_state="cancelled",
            now=datetime.now(UTC),
        )
        await db.commit()
    replacement = SimpleNamespace(
        market=scan.market, symbol=scan.symbol, order_no=uuid.uuid4().hex
    )
    second = await resting_rung(replacement, correlation_id=shared)

    assert await reconcile(scan, "1", **_CANCELLED) == "booked"

    assert (await first())[0] == "cancelled"
    assert await second() == ("resting", None)

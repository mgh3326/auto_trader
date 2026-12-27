import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.mcp_server.tooling import live_order_ledger as live
from app.mcp_server.tooling import order_journal
from app.models.execution_ledger import ExecutionLedger
from app.models.review import LiveOrderLedger
from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType
from app.services.brokers.kis.mock_scalping_exec.fill_evidence import (
    FillEvidence,
    FillVerdict,
)
from app.services.execution_ledger import recorded_fills

pytestmark = pytest.mark.unit
FILLED = datetime(2026, 9, 3, 1, tzinfo=UTC)


@pytest.fixture
def booking(monkeypatch):
    row = LiveOrderLedger(
        id=7,
        status="accepted",
        broker="upbit",
        market="crypto",
        symbol="BTC",
        order_no="abc",
        side="sell",
        currency="KRW",
    )
    evidence = FillEvidence(
        FillVerdict.FILLED, Decimal("1"), Decimal("1005"), None, "filled", ""
    )
    adapter = SimpleNamespace(fetch_evidence=AsyncMock(return_value=evidence))
    monkeypatch.setattr(live, "get_evidence_adapter", lambda broker: adapter)
    monkeypatch.setattr(live, "_order_session_factory", MagicMock())
    db = live._order_session_factory.return_value.return_value.__aenter__.return_value
    db.get = AsyncMock(return_value=row)
    db.commit = AsyncMock()
    fill = ExecutionLedger(
        broker="upbit",
        account_mode="live",
        instrument_type="crypto",
        symbol="BTC",
        broker_order_id="abc",
        side="sell",
        currency="KRW",
        source="reconciler",
        filled_at=FILLED,
        fill_seq=1,
        filled_qty=Decimal("1"),
        fee_amount=Decimal("0.0123"),
        fee_currency="KRW",
        fee_basis="broker_reported",
    )
    rows = AsyncMock(return_value=[fill])
    monkeypatch.setattr(recorded_fills, "recorded_fill_rows_for_order", rows)
    save = AsyncMock(return_value=31)
    close = AsyncMock(
        return_value={
            "journals_closed": 1,
            "closed_ids": [2],
            "total_pnl_pct": 1.2,
            "unmatched_quantity": Decimal(0),
        }
    )
    persist_outcome = live._update_live_ledger_outcome
    persist_block = live._record_live_boundary_block
    update = AsyncMock()
    block = AsyncMock()
    converge = AsyncMock(return_value=None)
    buy = AsyncMock(return_value={})
    # A later delta advances the order's trade row instead of inserting one.
    advance = AsyncMock(return_value=31)
    monkeypatch.setattr(order_journal, "_advance_order_fill", advance)
    monkeypatch.setattr(live, "_save_order_fill", save)
    monkeypatch.setattr(live, "_close_journals_on_sell", close)
    monkeypatch.setattr(live, "_update_live_ledger_outcome", update)
    monkeypatch.setattr(live, "_record_live_boundary_block", block)
    monkeypatch.setattr(live, "_converge_proposal_rung", converge)
    monkeypatch.setattr(live, "_create_trade_journal_for_buy", buy)
    return SimpleNamespace(
        row=row,
        adapter=adapter,
        db=db,
        persist_outcome=persist_outcome,
        persist_block=persist_block,
        rows=rows,
        save=save,
        close=close,
        update=update,
        block=block,
        converge=converge,
        buy=buy,
        advance=advance,
    )


@pytest.mark.asyncio
async def test_sell_uses_proven_fill_time_and_fee(booking):
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert booking.save.await_args.kwargs["fee"] == 0.0123
    assert booking.save.await_args.kwargs["trade_date"] == FILLED
    assert booking.close.await_args.kwargs["exit_at"] == FILLED
    assert booking.close.await_args.kwargs["journal_created_before"] == FILLED
    assert result["filled_at"] == FILLED.isoformat()
    assert result["fee"] == "0.0123"


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.asyncio
async def test_missing_facts_block_every_booking_write(booking, dry_run):
    booking.rows.return_value = []
    result = await live._reconcile_one_live_row(booking.row, dry_run=dry_run)
    assert result["action"] == "noop_fill_facts_unproven"
    assert result["reason_code"] == "fill_facts_missing"
    assert result["requires_manual_review"]
    for writer in (
        booking.save,
        booking.close,
        booking.buy,
        booking.update,
        booking.converge,
    ):
        writer.assert_not_awaited()
    assert booking.block.await_count == int(not dry_run)
    if not dry_run:
        assert booking.block.await_args.kwargs["reason_code"] == "fill_facts_missing"


@pytest.mark.asyncio
async def test_preview_includes_fill_facts(booking):
    result = await live._reconcile_one_live_row(booking.row, dry_run=True)
    booking.db.get.assert_not_awaited()
    booking.db.commit.assert_not_awaited()
    assert result["action"] == "would_book"
    assert result["filled_at"] == FILLED.isoformat()
    assert result["fee"] == "0.0123"
    booking.save.assert_not_awaited()


@pytest.mark.parametrize("closed", [0, 1])
@pytest.mark.asyncio
async def test_unmatched_sell_is_booked_with_review_detail(booking, closed):
    booking.rows.return_value[0].fee_amount = None
    booking.close.return_value.update(
        journals_closed=closed,
        closed_ids=[2] if closed else [],
        unmatched_quantity=Decimal("0.12345678") if closed else Decimal("1"),
    )
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "booked"
    assert result["requires_manual_review"]
    assert result["reason_code"] == "unmatched_sell_quantity"
    assert result["fee"] is None and result["fee_reason"] == "fee_not_recorded"
    assert result["unmatched_quantity"] == ("0.12345678" if closed else "1")
    assert (
        result["realized_pnl_pct"]
        == result["journal_pnl_pct"]
        == (1.2 if closed else None)
    )
    booking.save.assert_awaited_once()
    assert booking.update.await_args.kwargs["status"] == "filled"
    assert booking.update.await_args.kwargs["last_reconcile_detail"] == {
        "reason_code": "unmatched_sell_quantity",
        "unmatched_quantity": result["unmatched_quantity"],
        "sell_quantity": "1",
        "fee_reason": "fee_not_recorded",
    }


@pytest.mark.asyncio
async def test_missing_fee_only(booking):
    booking.rows.return_value[0].fee_amount = None
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["fee"] is None
    assert booking.save.await_args.kwargs["fee"] == 0
    assert booking.update.await_args.kwargs["last_reconcile_detail"] == {
        "reason_code": "fee_not_recorded"
    }


@pytest.mark.asyncio
async def test_batch_propagates_loader_error_as_anomaly(booking, monkeypatch):
    booking.rows.side_effect = RuntimeError("ledger unavailable")
    for name, value in [
        ("run_resting_rung_sweep", {}),
        ("_count_open_live_ledger_rows", 1),
        ("_count_beyond_reach_live_ledger_rows", 0),
        ("_list_open_live_ledger_rows", [booking.row]),
    ]:
        monkeypatch.setattr(live, name, AsyncMock(return_value=value))
    response = await live.live_reconcile_orders_impl(dry_run=False)
    outcome = response["reconciled"][0]
    assert outcome["verdict"] == "anomaly"
    assert outcome["error"] == "ledger unavailable"
    booking.block.assert_not_awaited()
    booking.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_inline_confirm_allows_booking_time(booking, monkeypatch):
    booking.rows.return_value = []
    monkeypatch.setattr(live, "_save_live_order_ledger", AsyncMock(return_value=7))
    monkeypatch.setattr(
        live, "_load_live_ledger_row", AsyncMock(return_value=booking.row)
    )
    monkeypatch.setattr(live, "publish_place_time_forecast", AsyncMock())
    result = await live._record_live_order(
        broker="upbit",
        account_scope="upbit_live",
        market="crypto",
        normalized_symbol="BTC",
        exchange=None,
        market_symbol="KRW-BTC",
        side="sell",
        order_kind="market",
        currency="KRW",
        order_no="abc",
        order_time=None,
        rt_cd="0",
        response_message=None,
        dry_run_result={"quantity": 1},
        execution_result={},
        reason=None,
        exit_reason=None,
        thesis=None,
        strategy=None,
        target_price=None,
        stop_loss=None,
        min_hold_days=None,
        notes=None,
        indicators_snapshot=None,
        inline_confirm=True,
    )
    assert result["fill_recorded"]
    assert result["inline_reconcile"]["fill_time_basis"] == "booking_time"
    assert "trade_date" not in booking.save.await_args.kwargs
    assert booking.close.await_args.kwargs["exit_at"] is None


@pytest.mark.parametrize("broker,already", [("kis", 0), ("upbit", 0.5)])
@pytest.mark.asyncio
async def test_other_bookings_preserve_arguments_and_result(
    booking, monkeypatch, broker, already
):
    booking.row.broker = broker
    booking.row.filled_qty = Decimal(str(already))
    if already:
        booking.row.trade_id = 31
    if broker == "kis":
        booking.row.market = "us"
        booking.row.currency = "USD"
        monkeypatch.setattr(
            live, "capture_reconcile_spot_fx", AsyncMock(return_value=None)
        )
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    booking.rows.assert_not_awaited()
    if already:
        booking.save.assert_not_awaited()
        booking.advance.assert_awaited_once_with(
            booking.db,
            trade_id=31,
            account="upbit",
            symbol="BTC",
            side="sell",
            previous_qty=Decimal("0.5"),
            cumulative_qty=Decimal("1"),
            avg_price=Decimal("1005"),
            fee=None,
        )
    else:
        booking.advance.assert_not_awaited()
        booking.save.assert_awaited_once_with(
            db=booking.db,
            symbol="BTC",
            instrument_type="equity_us",
            side="sell",
            price=1005.0,
            quantity=1,
            total_amount=1005,
            fee=0.0,
            currency=booking.row.currency,
            account=broker,
            order_id="abc",
        )
    booking.close.assert_awaited_once_with(
        db=booking.db,
        exit_at=None,
        symbol="BTC",
        sell_quantity=1 - already,
        sell_price=1005.0,
        exit_reason=None,
        account_type="live",
        account=broker,
        defensive_trim_ctx=None,
        sell_fx_rate=None,
        fx_rate_source=None,
        fx_pnl_accuracy=None,
    )
    assert set(result) == {
        "ledger_id",
        "order_id",
        "broker",
        "market",
        "symbol",
        "verdict",
        "filled_qty",
        "avg_price",
        "delta_qty",
        "journals_closed",
        "closed_journal_ids",
        "realized_pnl_pct",
        "realized_pnl_basis",
        "journal_pnl_pct",
        "action",
        "trade_id",
        "journal_id",
        *booking.close.return_value,
    }


@pytest.mark.parametrize("provided", [True, False])
@pytest.mark.asyncio
async def test_trade_date_insert(monkeypatch, provided):
    db = AsyncMock()
    db.execute.return_value = MagicMock(inserted_primary_key=(1,))
    monkeypatch.setattr(order_journal, "now_kst", lambda: FILLED)
    when = datetime(2026, 8, 3, tzinfo=UTC)
    await order_journal._save_order_fill(
        "BTC",
        "crypto",
        "sell",
        1,
        1,
        1,
        0,
        "KRW",
        "upbit",
        "abc",
        db=db,
        **({"trade_date": when} if provided else {}),
    )
    assert db.execute.await_args.args[0].compile().params["trade_date"] == (
        when if provided else FILLED
    )


@pytest.mark.asyncio
async def test_naive_trade_date_rejected_before_insert():
    db = AsyncMock()
    with pytest.raises(ValueError, match="timezone-aware"):
        await order_journal._save_order_fill(
            "BTC",
            "crypto",
            "sell",
            1,
            1,
            1,
            0,
            "KRW",
            "upbit",
            "abc",
            db=db,
            trade_date=datetime(2026, 8, 3),
        )
    db.execute.assert_not_awaited()


def test_booking_time_override_only_at_inline_confirm():
    callers = []
    for path in Path("app").rglob("*.py"):
        source = path.read_text()
        if "allow_booking_time" not in source:
            continue
        for fn in ast.walk(ast.parse(source)):
            if isinstance(fn, ast.AsyncFunctionDef):
                for call in ast.walk(fn):
                    if isinstance(call, ast.Call) and any(
                        arg.arg == "allow_booking_time" for arg in call.keywords
                    ):
                        callers.append((path.name, fn.name))
    assert callers == [("live_order_ledger.py", "_record_live_order")]


@pytest.fixture
def persisted(booking, monkeypatch):
    """Use the actual block and outcome writers against a shared in-memory row."""
    current = LiveOrderLedger(
        **{
            c.name: getattr(booking.row, c.name)
            for c in LiveOrderLedger.__table__.columns
        }
    )
    db = live._order_session_factory()().__aenter__.return_value
    db.get = AsyncMock(return_value=current)
    db.commit = AsyncMock()
    monkeypatch.setattr(live, "_update_live_ledger_outcome", booking.persist_outcome)
    monkeypatch.setattr(live, "_record_live_boundary_block", booking.persist_block)
    return current, db


@pytest.mark.asyncio
async def test_delayed_missing_facts_cannot_overwrite_sell_review(booking, persisted):
    current, db = persisted
    booking.close.return_value.update(
        journals_closed=0, unmatched_quantity=Decimal("1")
    )
    evidence = booking.adapter.fetch_evidence.return_value

    async def resume_after_booking(*args, **kwargs):
        # Another pass can book during the broker read, before the first lock.
        booking.adapter.fetch_evidence.side_effect = None
        booked = await live._reconcile_one_live_row(booking.row, dry_run=False)
        assert booked["action"] == "booked"
        booking.rows.return_value = []
        return evidence

    booking.adapter.fetch_evidence.side_effect = resume_after_booking
    delayed = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert delayed["action"] == "noop_terminal"
    booking.rows.assert_awaited_once()
    assert current.status == "filled"
    assert current.last_reconcile_detail == {
        "reason_code": "unmatched_sell_quantity",
        "unmatched_quantity": "1",
        "sell_quantity": "1",
    }
    assert db.get.await_args.kwargs["with_for_update"] == {"skip_locked": True}
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_clean_retry_clears_only_fill_block(booking, persisted, side):
    current, db = persisted
    current.side = booking.row.side = side
    fills = booking.rows.return_value
    fills[0].side = side
    booking.rows.return_value = []
    await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert current.last_reconcile_detail["reason_code"] == "fill_facts_missing"
    current.last_reconcile_detail["audit"] = "keep"
    booking.rows.return_value = fills
    await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert current.status == "filled"
    assert current.last_reconcile_detail == {"audit": "keep"}
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_legacy_close_without_quantity_has_no_sell_pnl(booking):
    booking.close.return_value.update(
        journals_closed=1, unmatched_quantity=Decimal("1"), total_pnl_pct=0.0
    )
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["realized_pnl_pct"] is None
    assert result["journal_pnl_pct"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status,quantity", [("partial", "0.1"), ("cancelled", "0")])
async def test_fill_block_requires_open_unbooked_row(
    booking, persisted, status, quantity
):
    current, db = persisted
    current.status = status
    current.filled_qty = Decimal(quantity)
    current.last_reconcile_detail = {"reason_code": "audit"}
    await live._record_live_boundary_block(
        ledger_id=current.id, reason_code="fill_facts_missing", detail="late"
    )
    assert current.last_reconcile_detail == {"reason_code": "audit"}
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_close_never_sells_twice(booking):
    booking.db.get.return_value = LiveOrderLedger(
        id=7, status="filled", filled_qty=Decimal("1")
    )
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "noop_terminal"
    booking.close.assert_not_awaited()
    booking.save.assert_not_awaited()
    booking.update.assert_not_awaited()
    booking.converge.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scanned,locked,action",
    [
        ("0", None, "skipped_row_locked"),
        ("0", "2", "noop_stale_evidence"),
        ("2", "2", "noop_stale_evidence"),
        ("0", "1", "noop_already_booked"),
    ],
)
async def test_locked_progress_decides_writes(booking, scanned, locked, action):
    booking.row.filled_qty = Decimal(scanned)
    current = (
        LiveOrderLedger(id=7, status="partial", filled_qty=Decimal(locked))
        if locked
        else None
    )
    booking.db.get.return_value = current
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == action
    booking.db.get.assert_awaited_once_with(
        LiveOrderLedger, 7, with_for_update={"skip_locked": True}
    )
    for helper in (booking.save, booking.close, booking.buy, booking.rows):
        helper.assert_not_awaited()
    if scanned == "2":
        assert result["requires_manual_review"]
        assert (
            result["reason_code"]
            == current.last_reconcile_detail["reason_code"]
            == "evidence_contradiction"
        )
        assert current.status == "partial" and current.filled_qty == 2
        booking.db.commit.assert_awaited_once()
    else:
        assert "requires_manual_review" not in result
        if current is not None:
            assert current.last_reconcile_detail is None
    if action == "noop_already_booked":
        booking.update.assert_awaited_once_with(
            db=booking.db,
            ledger_id=7,
            status="filled",
            filled_qty=Decimal(1),
            avg_fill_price=Decimal(1005),
        )
        booking.db.commit.assert_awaited_once()
        booking.converge.assert_awaited_once()
    else:
        booking.update.assert_not_awaited()
        booking.converge.assert_not_awaited()
        if scanned == "0":
            booking.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_locked_partial_adds_a_lot_and_skips_first_fill_facts(booking):
    booking.db.get.return_value = LiveOrderLedger(
        id=7,
        status="partial",
        broker="upbit",
        market="crypto",
        symbol="BTC",
        side="buy",
        filled_qty=Decimal("0.25"),
        trade_id=31,
        journal_id=91,
    )
    booking.buy.return_value = {"journal_id": 92}
    link = AsyncMock()
    with patch.object(live, "_link_journal_to_fill", link):
        result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "booked"
    assert result["delta_qty"] == 0.75
    assert booking.buy.await_args.kwargs["preview"]["quantity"] == 0.75
    assert link.await_args.kwargs["journal_id"] == 92
    assert link.await_args.kwargs["trade_id"] == 31
    # The ledger keeps the order's first lot.
    assert result["journal_id"] == booking.update.await_args.kwargs["journal_id"] == 91
    booking.save.assert_not_awaited()
    booking.rows.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cum,delta", [("1.000000004", 0), ("1.000000005", 0.00000001)])
async def test_locked_delta_at_storage_scale(booking, cum, delta):
    booking.row.filled_qty = Decimal("1")
    booking.row.trade_id = 31
    booking.adapter.fetch_evidence.return_value = FillEvidence(
        FillVerdict.FILLED, Decimal(cum), Decimal("1005"), None, "filled", ""
    )
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["delta_qty"] == delta
    assert result["action"] == ("booked" if delta else "noop_already_booked")
    assert booking.update.await_args.kwargs["filled_qty"] == Decimal("1") + Decimal(
        str(delta)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OSError("socket"),
        PoolTimeoutError(),
        OperationalError("stmt", {}, SimpleNamespace(sqlstate="40P01")),
    ],
)
async def test_retryable_booking_failure(booking, error):
    booking.close.side_effect = error
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "deferred_transient_retryable"
    assert result["retryable"]
    booking.update.assert_not_awaited()
    booking.db.commit.assert_not_awaited()
    booking.converge.assert_not_awaited()


@pytest.mark.asyncio
async def test_booking_failure_reaches_caller(booking):
    booking.close.side_effect = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="close failed"):
        await live._reconcile_one_live_row(booking.row, dry_run=False)
    booking.db.commit.assert_not_awaited()
    booking.converge.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_facts_and_booking_share_session_then_project(booking):
    async def project(*args, **kwargs):
        booking.db.commit.assert_awaited_once()

    booking.converge.side_effect = project
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "booked"
    assert booking.rows.await_args.args[0] is booking.db
    for writer in (booking.save, booking.close, booking.update):
        assert writer.await_args.kwargs["db"] is booking.db
    booking.converge.assert_awaited_once()


@pytest.mark.asyncio
async def test_preview_keeps_scanned_progress_without_lock_or_fx(booking, monkeypatch):
    booking.row.market = "us"
    booking.row.broker = "kis"
    booking.row.filled_qty = Decimal("2")
    fx = AsyncMock()
    monkeypatch.setattr(live, "capture_reconcile_spot_fx", fx)
    result = await live._reconcile_one_live_row(booking.row, dry_run=True)
    assert result == {
        "ledger_id": booking.row.id,
        "order_id": booking.row.order_no,
        "broker": "kis",
        "market": "us",
        "symbol": booking.row.symbol,
        "verdict": "filled",
        "action": "noop_already_booked",
        "delta_qty": -1.0,
        "avg_price": 1005.0,
        "filled_qty": 1.0,
    }
    live._order_session_factory.assert_not_called()
    fx.assert_not_awaited()


@pytest.mark.asyncio
async def test_us_fx_precedes_booking_lock(booking, monkeypatch):
    booking.row.market = "us"
    booking.row.broker = "kis"

    async def capture():
        booking.db.get.assert_not_awaited()
        return None

    fx = AsyncMock(side_effect=capture)
    monkeypatch.setattr(live, "capture_reconcile_spot_fx", fx)
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "booked"
    fx.assert_awaited_once()
    booking.db.get.assert_awaited_once()


@pytest.mark.parametrize(
    ("booked_avg", "cumulative_avg", "price"),
    [
        ("100", "110", Decimal("115")),
        (None, "110", Decimal("110")),
        ("100", "100", Decimal("100")),
        ("300", "100", None),
        ("330", "110", None),
        (None, "0", None),
    ],
    ids=["new-price", "no-booked-average", "same", "negative", "zero", "no-price"],
)
def test_price_of_the_new_shares(booked_avg, cumulative_avg, price):
    assert (
        order_journal._incremental_fill_price(
            booked_qty=Decimal("1"),
            booked_avg=None if booked_avg is None else Decimal(booked_avg),
            cumulative_qty=Decimal("3"),
            cumulative_avg=Decimal(cumulative_avg),
        )
        == price
    )


@pytest.mark.parametrize(
    ("trade_id", "advanced", "booked_avg", "action", "reason_code"),
    [
        (None, 31, None, "noop_unverified_trade", "trade_booking_conflict"),
        (31, None, None, "noop_unverified_trade", "trade_booking_conflict"),
        (
            31,
            31,
            "9000",
            "noop_inconsistent_fill_price",
            "invalid_incremental_fill_price",
        ),
    ],
    ids=["no-trade-id", "trade-refused", "non-positive-price"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.asyncio
async def test_refused_later_delta_writes_only_the_reason(
    booking, side, trade_id, advanced, booked_avg, action, reason_code
):
    booking.row.side = side
    booking.row.filled_qty = Decimal("0.5")
    booking.row.trade_id = trade_id
    booking.row.avg_fill_price = None if booked_avg is None else Decimal(booked_avg)
    booking.advance.return_value = advanced

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["action"] == action
    assert result["reason_code"] == reason_code
    assert result["requires_manual_review"] is True
    for writer in (
        booking.save,
        booking.close,
        booking.buy,
        booking.update,
    ):
        writer.assert_not_awaited()
    # hk 11180 — the refusal still moves the rung to the broker's state.
    booking.converge.assert_awaited_once_with(
        booking.row, terminal_state="filled", filled_qty=Decimal("1")
    )
    if action == "noop_inconsistent_fill_price" or trade_id is None:
        booking.advance.assert_not_awaited()
    assert booking.block.await_args.kwargs["reason_code"] == reason_code
    assert booking.block.await_args.kwargs["db"] is booking.db
    booking.db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("stored", "result", "expected"),
    [
        ("10", {"total_pnl_krw": 5.5}, Decimal("15.5")),
        (None, {"total_pnl_krw": 5.5}, None),
        ("10", {"total_pnl_krw": None}, None),
        ("10", {"total_pnl_krw": 5.5, "fx_unavailable_journal_ids": [1]}, None),
        ("10", {"total_pnl_krw": 5.5, "unmatched_quantity": Decimal("1")}, None),
        ("10", None, None),
    ],
    ids=["sum", "no-stored", "no-delta", "lot-without-fx", "unmatched", "no-close"],
)
def test_later_sell_pnl_is_never_a_partial_sum(stored, result, expected):
    row = LiveOrderLedger(total_pnl_krw=None if stored is None else Decimal(stored))

    order_journal._add_delta_sell_pnl(row, result)

    assert row.total_pnl_krw == expected


_SELL_PNL = {
    "security_pnl_usd": 80.0,
    "security_pnl_krw": 95000.0,
    "fx_pnl_krw": 41000.0,
    "total_pnl_krw": 136000.0,
}


@pytest.mark.parametrize(
    ("close", "complete"),
    [
        ({}, True),
        ({"fx_unavailable_journal_ids": [1]}, False),
        ({"unmatched_quantity": Decimal("1")}, False),
    ],
    ids=["whole-order", "lot-without-fx", "unmatched"],
)
@pytest.mark.asyncio
async def test_first_sell_booking_stores_no_partial_pnl(booking, close, complete):
    booking.row.market = "us"
    booking.row.broker = "kis"
    booking.close.return_value.update(_SELL_PNL, sell_fx_rate=1200.0, **close)

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["action"] == "booked"
    written = booking.update.await_args.kwargs
    assert written["sell_fx_rate"] == Decimal("1200")
    for column, value in _SELL_PNL.items():
        assert written[column] == (Decimal(str(value)) if complete else None)
        # The outcome still reports what the close computed.
        assert result[column] == value


@pytest.mark.asyncio
async def test_lot_without_entry_price_leaves_sell_pnl_incomplete():
    lots = [
        TradeJournal(
            id=number,
            symbol="AAPL",
            instrument_type=InstrumentType.equity_us,
            side="buy",
            thesis="hk 11180",
            status=JournalStatus.active,
            entry_price=entry_price,
            quantity=Decimal("1"),
            buy_fx_rate=Decimal("1000"),
        )
        for number, entry_price in ((1, Decimal("90")), (2, None))
    ]
    db = MagicMock()
    db.execute = AsyncMock()
    db.execute.return_value.scalars = MagicMock(
        return_value=SimpleNamespace(all=lambda: lots)
    )
    db.flush = AsyncMock()

    result = await order_journal._close_journals_on_sell(
        symbol="AAPL",
        sell_quantity=2.0,
        sell_price=100.0,
        sell_fx_rate=1100.0,
        db=db,
    )

    assert result["closed_ids"] == [1, 2]
    assert result["fx_unavailable_journal_ids"] == [2]
    assert order_journal._sell_pnl_is_partial(result)


def _fill(qty="1", *, cancelled=False, paid_fee=None, verdict=FillVerdict.PARTIAL):
    return FillEvidence(
        verdict,
        Decimal(qty),
        Decimal("1005"),
        None,
        verdict.value,
        "",
        order_cancelled=cancelled,
        paid_fee=None if paid_fee is None else Decimal(paid_fee),
    )


@pytest.mark.parametrize(
    "evidence,status,rung",
    [
        (_fill(), "partial", "partially_filled"),
        (_fill(cancelled=True), "cancelled", "cancelled"),
        (_fill(cancelled=True, verdict=FillVerdict.FILLED), "filled", "filled"),
    ],
    ids=["waiting", "cancelled-remainder", "cancel-without-remainder"],
)
@pytest.mark.asyncio
async def test_cancel_state_decides_the_booked_status(booking, evidence, status, rung):
    booking.adapter.fetch_evidence.return_value = evidence
    result = await live._reconcile_one_live_row(booking.row, dry_run=False)
    assert result["action"] == "booked"
    assert booking.update.await_args.kwargs["status"] == status
    assert booking.update.await_args.kwargs["filled_qty"] == Decimal("1")
    booking.converge.assert_awaited_once_with(
        booking.row, terminal_state=rung, filled_qty=Decimal("1")
    )


@pytest.mark.parametrize(
    "dry_run,action", [(True, "would_mark_cancelled"), (False, "marked_cancelled")]
)
@pytest.mark.asyncio
async def test_cancel_with_nothing_new_only_closes_the_row(booking, dry_run, action):
    booking.row.status = "partial"
    booking.row.filled_qty = Decimal("1")
    # Booked at another price than this snapshot reports.
    booking.row.avg_fill_price = Decimal("101")
    booking.adapter.fetch_evidence.return_value = _fill(cancelled=True, paid_fee="9")

    result = await live._reconcile_one_live_row(booking.row, dry_run=dry_run)

    assert result["action"] == action
    for writer in (booking.save, booking.close, booking.buy, booking.advance):
        writer.assert_not_awaited()
    if dry_run:
        booking.db.get.assert_not_awaited()
        booking.update.assert_not_awaited()
        booking.converge.assert_not_awaited()
    else:
        # No quantity or average: the booked ones stay.
        booking.update.assert_awaited_once_with(
            db=booking.db, ledger_id=7, status="cancelled"
        )
        booking.db.commit.assert_awaited_once()
        booking.converge.assert_awaited_once_with(
            booking.row, terminal_state="cancelled", filled_qty=Decimal("1")
        )


@pytest.mark.parametrize(
    "action",
    [
        "noop_fill_facts_unproven",
        "noop_unverified_trade",
        "noop_inconsistent_fill_price",
        "noop_stale_evidence",
        "skipped_row_locked",
    ],
)
@pytest.mark.asyncio
async def test_refused_cancel_leaves_the_row_open(booking, action):
    booking.adapter.fetch_evidence.return_value = _fill(cancelled=True)
    if action == "noop_fill_facts_unproven":
        booking.rows.return_value = []
    else:
        booking.row.status = "partial"
        booking.row.filled_qty = Decimal("0.5")
        booking.row.trade_id = 31
    if action == "noop_unverified_trade":
        booking.row.trade_id = None
    elif action == "noop_inconsistent_fill_price":
        booking.row.avg_fill_price = Decimal("9000")
    elif action == "noop_stale_evidence":
        booking.row.filled_qty = Decimal("2")
    elif action == "skipped_row_locked":
        booking.db.get.return_value = None

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["action"] == action
    # Only the outcome writer changes the row's status.
    booking.update.assert_not_awaited()
    if action in ("noop_unverified_trade", "noop_inconsistent_fill_price"):
        booking.converge.assert_awaited_once_with(
            booking.row, terminal_state="partially_filled", filled_qty=Decimal("1")
        )
    else:
        booking.converge.assert_not_awaited()


@pytest.mark.parametrize(
    "facts_fee,paid_fee,stored,reason",
    [
        ("0.0123", "9", "0.0123", None),
        ("0.0123", None, "0.0123", None),
        (None, "9", "9", None),
        (None, None, None, "fee_not_recorded"),
    ],
    ids=["facts-win", "facts-only", "paid-fee", "neither"],
)
@pytest.mark.asyncio
async def test_first_booking_fee(booking, facts_fee, paid_fee, stored, reason):
    booking.rows.return_value[0].fee_amount = (
        None if facts_fee is None else Decimal(facts_fee)
    )
    booking.adapter.fetch_evidence.return_value = _fill(
        verdict=FillVerdict.FILLED, paid_fee=paid_fee
    )

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["fee"] == stored
    assert result.get("fee_reason") == reason
    assert booking.save.await_args.kwargs["fee"] == float(stored or 0)
    assert booking.update.await_args.kwargs["last_reconcile_detail"] == (
        {} if reason is None else {"reason_code": reason}
    )


@pytest.mark.parametrize("paid_fee", ["9", None])
@pytest.mark.asyncio
async def test_inline_confirm_fee(booking, paid_fee):
    booking.rows.return_value = []
    booking.adapter.fetch_evidence.return_value = _fill(
        verdict=FillVerdict.FILLED, paid_fee=paid_fee
    )

    result = await live._reconcile_one_live_row(
        booking.row, dry_run=False, allow_booking_time=True
    )

    assert result["action"] == "booked"
    assert result.get("fee") == paid_fee
    assert booking.save.await_args.kwargs["fee"] == float(paid_fee or 0)


@pytest.mark.parametrize("paid_fee", ["9", None])
@pytest.mark.asyncio
async def test_later_delta_fee_is_the_cumulative_paid_fee(booking, paid_fee):
    booking.row.status = "partial"
    booking.row.filled_qty = Decimal("0.5")
    booking.row.trade_id = 31
    booking.adapter.fetch_evidence.return_value = _fill(
        verdict=FillVerdict.FILLED, paid_fee=paid_fee
    )

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["action"] == "booked"
    assert booking.advance.await_args.kwargs["fee"] == (
        None if paid_fee is None else Decimal(paid_fee)
    )


@pytest.mark.parametrize(
    "stored,paid_fee,kept",
    [
        ({"reason_code": "fee_not_recorded"}, "9", None),
        (
            {
                "reason_code": "unmatched_sell_quantity",
                "unmatched_quantity": "0.1",
                "fee_reason": "fee_not_recorded",
            },
            "9",
            {"reason_code": "unmatched_sell_quantity", "unmatched_quantity": "0.1"},
        ),
        (
            {"reason_code": "fee_not_recorded"},
            None,
            {"reason_code": "fee_not_recorded"},
        ),
    ],
    ids=["fee-only", "beside-unmatched", "still-missing"],
)
@pytest.mark.asyncio
async def test_later_delta_clears_only_the_missing_fee_marker(
    booking, stored, paid_fee, kept
):
    booking.row.status = "partial"
    booking.row.filled_qty = Decimal("0.5")
    booking.row.trade_id = 31
    booking.row.last_reconcile_detail = stored
    booking.adapter.fetch_evidence.return_value = _fill(
        cancelled=True, paid_fee=paid_fee
    )

    result = await live._reconcile_one_live_row(booking.row, dry_run=False)

    assert result["action"] == "booked"
    assert booking.row.last_reconcile_detail == kept


def _projection(monkeypatch, owner):
    factory = MagicMock()
    monkeypatch.setattr(live, "_order_session_factory", factory)
    db = factory.return_value.return_value.__aenter__.return_value
    db.commit = AsyncMock()
    service = MagicMock()
    service.record_fill_evidence = AsyncMock(
        return_value=SimpleNamespace(state="other")
    )
    service.find_order_rung = AsyncMock(return_value=owner)
    service.record_fill_evidence_for_rung = AsyncMock(
        return_value=SimpleNamespace(state="cancelled")
    )
    monkeypatch.setattr(
        "app.services.order_proposals.OrderProposalsService",
        MagicMock(return_value=service),
    )
    row = LiveOrderLedger(
        id=7,
        order_no="abc",
        symbol="KRW-BTC",
        market="crypto",
        correlation_id="corr",
        idempotency_key="idem",
    )
    return service, db, row


@pytest.mark.parametrize(
    "owner", [(5, "BTC", "crypto"), None], ids=["own-rung", "no-rung"]
)
@pytest.mark.asyncio
async def test_cancel_with_a_fill_writes_the_orders_exact_rung_once(monkeypatch, owner):
    service, db, row = _projection(monkeypatch, owner)

    result = await live._converge_proposal_rung(
        row, terminal_state="cancelled", filled_qty=Decimal("1")
    )

    service.record_fill_evidence.assert_not_awaited()
    order = {
        "broker_order_id": "abc",
        "idempotency_key": "idem",
        "account_mode": "upbit",
    }
    service.find_order_rung.assert_awaited_once_with(**order)
    db.commit.assert_awaited_once()
    if owner is None:
        assert result is None
        service.record_fill_evidence_for_rung.assert_not_awaited()
    else:
        assert result == {"converged": True, "proposal_rung_state": "cancelled"}
        service.record_fill_evidence_for_rung.assert_awaited_once()
        written = service.record_fill_evidence_for_rung.await_args.kwargs
        assert written.pop("now").tzinfo is not None
        # The shared correlation id takes no part; the rung's symbol does.
        assert written == {
            "rung_id": 5,
            "correlation_id": None,
            "symbol": "BTC",
            "market": "crypto",
            "filled_qty": Decimal("1"),
            "terminal_state": "cancelled",
            **order,
        }


@pytest.mark.parametrize(
    "terminal_state,filled", [("cancelled", None), ("filled", "1")]
)
@pytest.mark.asyncio
async def test_other_projections_are_unchanged(monkeypatch, terminal_state, filled):
    service, _, row = _projection(monkeypatch, None)
    quantity = None if filled is None else Decimal(filled)

    await live._converge_proposal_rung(
        row, terminal_state=terminal_state, filled_qty=quantity
    )

    service.record_fill_evidence.assert_awaited_once()
    written = service.record_fill_evidence.await_args.kwargs
    assert (written["terminal_state"], written["filled_qty"]) == (
        terminal_state,
        quantity,
    )
    service.record_fill_evidence_for_rung.assert_not_awaited()

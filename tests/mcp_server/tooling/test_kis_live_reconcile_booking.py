import datetime
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from app.mcp_server.tooling import kis_live_ledger as kl
from app.models.review import KISLiveOrderLedger

pytestmark = pytest.mark.asyncio


@pytest.fixture
def booking(monkeypatch):
    row = KISLiveOrderLedger(
        id=19,
        order_no="0029",
        created_at=datetime.datetime(2026, 6, 8, 16, tzinfo=datetime.UTC),
        symbol="047810",
        side="buy",
        instrument_type="equity_kr",
        status="accepted",
    )
    fetch = AsyncMock()
    events = []
    db = AsyncMock()
    db.get.return_value = row
    savepoint = AsyncMock()
    db.begin_nested = Mock()

    @asynccontextmanager
    async def begin_nested():
        yield savepoint

    db.begin_nested.side_effect = begin_nested
    db.savepoint = savepoint

    @asynccontextmanager
    async def session():
        yield db

    async def save(**kwargs):
        events.append(("trade", kwargs["quantity"], kwargs.get("db")))
        return 107

    async def buy(**kwargs):
        events.append(("journal", kwargs["preview"]["quantity"], kwargs.get("db")))
        return {"journal_id": 64}

    async def update(**kwargs):
        events.append(("ledger", kwargs["status"], kwargs.get("db")))
        row.status = kwargs["status"]
        for key in ("filled_qty", "avg_fill_price", "trade_id", "journal_id"):
            if kwargs.get(key) is not None:
                setattr(row, key, kwargs[key])
        return True

    async def commit():
        events.append(("commit", row.status, db))

    db.commit.side_effect = commit
    monkeypatch.setattr(kl, "_order_session_factory", lambda: session)
    monkeypatch.setattr(kl, "_fetch_live_daily_rows", fetch)
    monkeypatch.setattr(kl, "_save_order_fill", save)
    monkeypatch.setattr(kl, "_create_trade_journal_for_buy", buy)
    monkeypatch.setattr(kl, "_link_journal_to_fill", AsyncMock())
    monkeypatch.setattr(kl, "_update_ledger_outcome", update)
    monkeypatch.setattr(kl, "_converge_kis_proposal_rung", AsyncMock(return_value=None))
    return row, fetch, events, db


def snapshot(**fields):
    return {
        "odno": "29",
        "ord_dt": "20260609",
        "pdno": "047810",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "2",
        "tot_ccld_qty": "1",
        "avg_prvs": "126000",
    } | fields


async def test_distinct_cumulative_snapshots_book_one_and_rerun_books_zero(booking):
    row, fetch, events, _ = booking
    fetch.return_value = [snapshot(), snapshot(rmn_qty="1", odno="00029")]
    first = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert first["delta_qty"] == 1.0
    assert first["action"] == "booked_partial"
    assert row.filled_qty == Decimal("1")
    events.clear()

    second = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert second["delta_qty"] == 0.0
    assert second["action"] == "noop_already_booked"
    assert all(event[0] not in {"trade", "journal"} for event in events)


async def test_partial_cancel_books_then_closes_in_one_transaction(booking):
    row, fetch, events, db = booking
    fetch.return_value = [snapshot(ord_qty="10", tot_ccld_qty="4", cncl_yn="Y")]
    deferred = await kl._reconcile_one_ledger_row(
        row, dry_run=False, scope="terminal_only"
    )
    assert deferred["action"] == "deferred_fill_booking"
    assert events == []

    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["action"] == "booked_cancelled"
    assert row.filled_qty == Decimal("4")
    assert row.status == "cancelled"
    assert events == [
        ("trade", 4.0, db),
        ("journal", 4.0, db),
        ("ledger", "cancelled", db),
        ("commit", "cancelled", db),
    ]


async def test_unmatched_sell_keeps_the_ledger_open(booking, monkeypatch):
    row, fetch, events, db = booking
    row.side = "sell"
    fetch.return_value = [snapshot(sll_buy_dvsn_cd="01", tot_ccld_qty="2")]
    close = AsyncMock(
        return_value={
            "journals_closed": 1,
            "closed_ids": [64],
            "total_pnl_pct": 1.0,
            "unmatched_quantity": Decimal("1"),
        }
    )
    monkeypatch.setattr(kl, "_close_journals_on_sell", close)

    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["reason"] == "unmatched_sell_quantity"
    assert result["requires_manual_review"] is True
    assert row.status == "accepted"
    assert row.filled_qty is None
    assert not any(event[0] == "ledger" for event in events)
    assert events[-1] == ("commit", "accepted", db)
    assert close.call_args.kwargs["db"] is db
    db.savepoint.rollback.assert_awaited_once()


async def test_normal_full_fill_result_matches_base_bytes(booking):
    row, fetch, _, _ = booking
    fetch.return_value = [snapshot(tot_ccld_qty="2")]

    result = await kl._reconcile_one_ledger_row(row, dry_run=False)

    assert json.dumps(result).encode() == (
        b'{"ledger_id": 19, "order_id": "0029", "symbol": "047810", "side": "buy", '
        b'"verdict": "filled", "filled_qty": 2.0, "avg_price": 126000.0, '
        b'"delta_qty": 2.0, "action": "booked_filled", "trade_id": 107, "journal_id": 64}'
    )


async def test_maximum_snapshot_uses_its_own_identity_and_price(booking):
    row, fetch, _, _ = booking
    fetch.return_value = [
        snapshot(ord_qty="10", tot_ccld_qty="1"),
        snapshot(ord_qty="10", tot_ccld_qty="4", avg_prvs="", tot_ccld_amt="520000"),
        snapshot(ord_qty="10", tot_ccld_qty="10", ord_dt="20260608", cncl_yn="Y"),
        snapshot(ord_qty="10", tot_ccld_qty="10", pdno="000660", cncl_yn="Y"),
        snapshot(ord_qty="10", tot_ccld_qty="10", sll_buy_dvsn_cd="01", cncl_yn="Y"),
        snapshot(ord_qty="10", tot_ccld_qty="10", odno="30", cncl_yn="Y"),
    ]
    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["action"] == "booked_partial"
    assert result["delta_qty"] == 4.0
    assert result["avg_price"] == 130000.0


@pytest.mark.parametrize("hour, status", [(19, "partial"), (20, "expired")])
async def test_partial_expiry_requires_nxt_close(booking, monkeypatch, hour, status):
    row, fetch, _, _ = booking
    monkeypatch.setattr(
        kl, "now_kst", lambda: datetime.datetime(2026, 6, 9, hour, 5, tzinfo=kl.KST)
    )
    fetch.return_value = [snapshot(ord_qty="10", tot_ccld_qty="4", rjct_qty="6")]
    out = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert out["action"] == f"booked_{status}"
    assert row.status == status
    assert row.filled_qty == Decimal("4")


async def test_partial_cancel_waits_for_successful_booking(booking, monkeypatch):
    row, fetch, events, db = booking
    fetch.return_value = [snapshot(ord_qty="10", tot_ccld_qty="4", cncl_yn="Y")]
    monkeypatch.setattr(kl, "_save_order_fill", AsyncMock(return_value=None))

    out = await kl._reconcile_one_ledger_row(row, dry_run=False)

    assert out["reason"] == "trade_booking_conflict"
    assert row.status == "accepted"
    assert row.filled_qty is None
    assert events == []
    db.savepoint.rollback.assert_awaited_once()
    kl._converge_kis_proposal_rung.assert_not_awaited()


async def test_terminal_only_can_close_an_already_booked_partial(booking):
    row, fetch, events, db = booking
    row.status = "partial"
    row.filled_qty = Decimal("4")
    fetch.return_value = [snapshot(ord_qty="10", tot_ccld_qty="4", cncl_yn="Y")]

    out = await kl._reconcile_one_ledger_row(row, dry_run=False, scope="terminal_only")

    assert out["action"] == "marked_cancelled"
    assert row.filled_qty == Decimal("4")
    assert events == [("ledger", "cancelled", db), ("commit", "cancelled", db)]


async def test_sell_retry_cannot_consume_buy_lots_created_after_order(
    booking, monkeypatch
):
    row, fetch, _, _ = booking
    row.side = "sell"
    row.order_time = "005900"  # KST order time precedes the 01:00 ledger insert.
    row.raw_response = {"rt_cd": "0"}
    fetch.return_value = [snapshot(sll_buy_dvsn_cd="01", tot_ccld_qty="2")]
    lot_dates = [row.created_at - datetime.timedelta(hours=1)]

    async def close(*, journal_created_before=None, **_):
        matched = sum(
            1
            for date in lot_dates
            if journal_created_before is None or date <= journal_created_before
        )
        return {
            "journals_closed": matched,
            "closed_ids": list(range(matched)),
            "total_pnl_pct": 1.0,
            "unmatched_quantity": Decimal(2 - matched),
        }

    monkeypatch.setattr(kl, "_close_journals_on_sell", close)
    first = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert first["reason"] == "unmatched_sell_quantity"

    first_miss = row.raw_response.get("last_reconcile_detail", {}).get(
        "unmatched_sell_since"
    )
    lot_dates.append(row.created_at - datetime.timedelta(seconds=30))
    replay = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert replay["action"] == "noop_unmatched_sell"
    assert row.status == "accepted"
    assert first_miss is not None
    assert (
        row.raw_response["last_reconcile_detail"]["unmatched_sell_since"] == first_miss
    )
    assert row.raw_response["rt_cd"] == "0"


@pytest.mark.parametrize(
    "filled, confirmed, cancel_remaining, action",
    [
        (0, None, 0, "noop_pending"),
        (0, 6, 0, "noop_pending"),
        (0, 10, 0, "marked_cancelled"),
        (4, None, 0, "booked_partial"),
        (4, 5, 0, "booked_partial"),
        (4, 6, 1, "booked_partial"),
        (4, 6, 0, "booked_cancelled"),
    ],
)
async def test_linked_cancel_must_account_for_entire_remainder(
    booking, filled, confirmed, cancel_remaining, action
):
    row, fetch, _, _ = booking
    fetch.return_value = [
        snapshot(ord_qty="10", tot_ccld_qty=str(filled), rmn_qty=str(10 - filled)),
        snapshot(
            odno="30",
            orgn_odno="00029",
            sll_buy_dvsn_cd_name="매수취소",
            ord_qty=str(10 - filled),
            tot_ccld_qty="0",
            cncl_cfrm_qty=None if confirmed is None else str(confirmed),
            rmn_qty=str(cancel_remaining),
        ),
    ]
    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["action"] == action
    assert (row.filled_qty or Decimal("0")) == Decimal(filled)
    if action in ("noop_pending", "booked_partial"):
        assert result["reason"] == "evidence_incomplete"


@pytest.mark.parametrize(
    "side, linked_qty, repointed",
    [("buy", 1, False), ("sell", 1, False), ("buy", 2, True)],
)
async def test_partial_delta_uses_ledger_progress_and_linked_trade(
    booking, monkeypatch, side, linked_qty, repointed
):
    from app.models.review import Trade

    row, fetch, events, db = booking
    row.side = side
    row.status = "partial"
    row.filled_qty = Decimal("2")
    row.avg_fill_price = Decimal("126000")
    row.trade_id = 107
    row.journal_id = 64 if side == "buy" else None
    trade = Trade(
        id=107,
        order_id="27" if repointed else row.order_no,
        account="kis",
        symbol=row.symbol,
        side=side,
        quantity=Decimal(linked_qty),
        total_amount=Decimal("126000") * linked_qty,
    )
    original_trade_order = trade.order_id

    async def get(model, *args, **kwargs):
        return trade if model is Trade else row

    db.get.side_effect = get
    # The old conditional UPDATE cannot match the stale quantity or order number.
    db.execute.return_value = Mock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    close = AsyncMock(
        return_value={
            "journals_closed": 1,
            "closed_ids": [64],
            "total_pnl_pct": 0.0,
            "unmatched_quantity": Decimal("0"),
        }
    )
    monkeypatch.setattr(kl, "_close_journals_on_sell", close)
    fetch.return_value = [
        snapshot(
            ord_qty="10",
            tot_ccld_qty="3",
            cncl_yn="Y",
            sll_buy_dvsn_cd="01" if side == "sell" else "02",
        )
    ]

    result = await kl._reconcile_one_ledger_row(row, dry_run=False)

    assert result["action"] == "booked_cancelled"
    assert result["delta_qty"] == 1.0
    if side == "buy":
        assert ("journal", 1.0, db) in events
    else:
        assert close.await_args.kwargs["sell_quantity"] == 1.0
    assert trade.quantity == 3
    assert trade.total_amount == 378000
    assert trade.order_id == original_trade_order
    assert row.filled_qty == Decimal("3")


async def test_manual_cancel_ack_keeps_open_until_four_fills_are_booked(
    booking, monkeypatch
):
    from app.mcp_server.tooling import orders_modify_cancel as mc
    from app.services.market_close_digest.queries import SqlAlchemyDigestSources

    row, fetch, events, db = booking
    row.quantity = Decimal("10")
    row.amount = Decimal("1260000")
    row.trade_date = row.created_at
    row.raw_response = {"rt_cd": "0"}
    db.execute.return_value = Mock(rowcount=1)
    db.execute.return_value.scalar_one_or_none.return_value = row
    monkeypatch.setattr(
        mc, "_cancel_kis_domestic", AsyncMock(return_value={"success": True})
    )

    result = await mc.cancel_order_impl(row.order_no, symbol=row.symbol, market="kr")

    assert result["success"] is True
    assert row.status == "accepted"
    assert row.filled_qty is None
    assert row.raw_response["rt_cd"] == "0"
    assert row.raw_response.get("last_reconcile_detail", {}).get("cancel_requested_at")
    assert events == [("commit", "accepted", db)]
    events.clear()

    original = snapshot(ord_qty="10", tot_ccld_qty="4")
    confirm = snapshot(
        odno="30",
        orgn_odno="29",
        sll_buy_dvsn_cd_name="매수취소",
        ord_qty="6",
        tot_ccld_qty="0",
        cncl_cfrm_qty="6",
        rmn_qty="0",
    )
    fetch.return_value = [original, confirm]
    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["action"] == "booked_cancelled"
    assert row.status == "cancelled"
    assert row.filled_qty == Decimal("4")
    assert events == [
        ("trade", 4.0, db),
        ("journal", 4.0, db),
        ("ledger", "cancelled", db),
        ("commit", "cancelled", db),
    ]

    db.scalars.return_value = Mock()
    db.scalars.return_value.all.return_value = [row]
    fills = await SqlAlchemyDigestSources(db)._kis_fills(
        row.trade_date, row.trade_date + datetime.timedelta(hours=1)
    )
    assert [(fill.qty, fill.price, fill.notional) for fill in fills] == [
        (Decimal("4"), Decimal("126000"), Decimal("504000"))
    ]


async def test_linked_cancel_without_original_fill_snapshot_stays_open(booking):
    row, fetch, events, _ = booking
    fetch.return_value = [
        snapshot(
            odno="30",
            orgn_odno="29",
            sll_buy_dvsn_cd_name="매수취소",
            ord_qty="6",
            tot_ccld_qty="0",
            cncl_cfrm_qty="6",
            rmn_qty="0",
        )
    ]
    result = await kl._reconcile_one_ledger_row(row, dry_run=False)
    assert result["reason"] == "evidence_incomplete"
    assert row.status == "accepted"
    assert not events

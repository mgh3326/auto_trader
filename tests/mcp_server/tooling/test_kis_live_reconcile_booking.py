import datetime
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock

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
        for key in ("filled_qty", "trade_id", "journal_id"):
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
    assert not any(event[0] in {"ledger", "commit"} for event in events)
    assert close.call_args.kwargs["db"] is db
    db.rollback.assert_awaited_once()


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
    db.rollback.assert_awaited_once()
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

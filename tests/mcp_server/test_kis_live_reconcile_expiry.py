# tests/mcp_server/test_kis_live_reconcile_expiry.py
"""ROB-476/ROB-487 — reconcile 커널: NXT-aware expiry + 실 row 형태 증거.

fixture 는 실 TTTC8001R 행 형태 (2026-06-10 라이브 read-only 프로브로 확정):
prcs_stat_name / rvse_cncl_dvsn_* 키는 존재하지 않는다. classify_fill_evidence /
classify_day_order_expiry / nxt_session_closed 는 실물을 사용한다 (self-fulfilling
mock 금지).
"""

import datetime
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.mcp_server.tooling import kis_live_ledger as mod

KST = datetime.timezone(datetime.timedelta(hours=9))

_CREATED_0609 = datetime.datetime(2026, 6, 9, 15, 31, 25, tzinfo=KST)


def _ledger_row(created_at=_CREATED_0609):
    return SimpleNamespace(
        id=19,
        status="accepted",
        filled_qty=None,
        journal_id=None,
        order_no="0029287200",
        symbol="047810",
        side="buy",
        instrument_type="equity_kr",
        fee=0,
        currency="KRW",
        created_at=created_at,
        trade_date=created_at,
        thesis="t",
        strategy="s",
        target_price=None,
        stop_loss=None,
        min_hold_days=None,
        notes=None,
        indicators_snapshot=None,
        exit_reason=None,
        reason=None,
    )


@pytest.fixture(autouse=True)
def fake_order_session(monkeypatch):
    db = AsyncMock()
    db.get.return_value = _ledger_row()

    @asynccontextmanager
    async def savepoint():
        yield AsyncMock()

    db.begin_nested = Mock(side_effect=savepoint)

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(mod, "_order_session_factory", lambda: session)
    return db


def _broker_row(**overrides):
    row = {
        "odno": "0029287200",
        "orgn_odno": "0000000000",
        "pdno": "047810",
        "sll_buy_dvsn_cd_name": "매수",
        "ord_qty": "2",
        "ord_unpr": "126000",
        "tot_ccld_qty": "0",
        "rjct_qty": "0",
        "rmn_qty": "2",
        "cncl_yn": "N",
        "excg_id_dvsn_cd": "SOR",
        "ord_tmd": "153125",
    }
    row.update(overrides)
    return row


def test_kernel_no_longer_uses_xkrx_session_classifier():
    # ROB-487: XKRX 15:30 분류기는 reconcile 경로에서 제거 — NXT 술어만 사용.
    assert not hasattr(mod, "kr_market_data_state")
    assert not hasattr(mod, "DATA_STATE_MARKET_CLOSED")
    assert hasattr(mod, "nxt_session_closed")


@pytest.mark.asyncio
async def test_known_order_date_uses_exact_date_daily_order_window():
    # 실 KIS TTTC8001R은 prior-day 주문에 대해 order_date..today multi-day
    # 조회가 KIER2570 으로 거부될 수 있다. ledger 주문일을 아는 reconcile은
    # start_date == end_date == 주문일로 조회해야 한다.
    calls = []

    class FakeKIS:
        async def inquire_daily_order_domestic(self, **kwargs):
            calls.append(kwargs)
            return []

    with (
        patch.object(mod, "_create_live_kis_client", return_value=FakeKIS()),
        patch.object(mod, "_today_yyyymmdd", return_value="20260610"),
    ):
        rows = await mod._fetch_live_daily_rows(
            symbol="035420",
            order_no="0038569700",
            order_trade_date=datetime.date(2026, 6, 8),
        )

    assert rows == []
    assert calls == [
        {
            "start_date": "20260608",
            "end_date": "20260608",
            "stock_code": "035420",
            "order_number": "0038569700",
            "is_mock": False,
        }
    ]


@pytest.mark.asyncio
async def test_unfilled_sor_during_nxt_session_stays_pending():
    # 6/9 19:02 KST 조기 expiry 재발 방지: NXT 마감(20:00) 전에는 expire 금지.
    rows = [_broker_row()]  # tot_ccld_qty=0, rjct_qty=0, rmn_qty=2 → 생존
    now = datetime.datetime(2026, 6, 9, 19, 2, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["verdict"] == "pending"
    assert out["action"] == "noop_pending"
    upd.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_rjct_before_nxt_close_stays_pending():
    # rjct_qty 의 장중 채움 여부 미확인 → 20:00 전에는 fail-closed pending.
    rows = [_broker_row(rjct_qty="2", rmn_qty="0")]
    now = datetime.datetime(2026, 6, 9, 19, 59, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["action"] == "noop_pending"
    upd.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_rjct_after_nxt_close_marks_expired():
    # (c) 20:00 이후 + rjct_qty == ord_qty 브로커 증거 → expired.
    rows = [_broker_row(rjct_qty="2", rmn_qty="0")]
    now = datetime.datetime(2026, 6, 9, 20, 5, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()) as conv,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["verdict"] == "expired"
    assert out["action"] == "marked_expired"
    upd.assert_awaited_once()
    assert upd.call_args.kwargs["status"] == "expired"
    # ROB-719 gap C: expiry evidence converges the rung in the same pass.
    conv.assert_awaited_once()
    assert conv.await_args.kwargs["ledger_status"] == "expired"


@pytest.mark.asyncio
async def test_full_rjct_after_nxt_close_dry_run_does_not_write():
    rows = [_broker_row(rjct_qty="2", rmn_qty="0")]
    now = datetime.datetime(2026, 6, 9, 20, 5, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()) as conv,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=True)
    assert out["verdict"] == "expired"
    assert out["action"] == "would_mark_expired"
    upd.assert_not_awaited()
    # dry-run must not touch the proposal rung either.
    conv.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_rjct_evidence_after_close_stays_pending():
    # 순수 time-guard 폐기 회귀: 20:00 후라도 broker 증거 없으면 expire 금지.
    rows = [_broker_row(rjct_qty="0", rmn_qty="2")]
    now = datetime.datetime(2026, 6, 9, 20, 5, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["action"] == "noop_pending"
    upd.assert_not_awaited()


@pytest.mark.asyncio
async def test_next_day_reconcile_books_prior_day_fill_via_exact_order_date():
    # (a) 6/9 주문을 6/10 아침에 reconcile: 주문일 exact-date 조회
    # (order_trade_date) 로 전일 체결(tot_ccld_qty=2)을 보고 book 한다 —
    # KAI 047810 실측 형태.
    fill_row = _broker_row(tot_ccld_qty="2", rmn_qty="0", avg_prvs="126000")
    now = datetime.datetime(2026, 6, 10, 9, 3, tzinfo=KST)
    with (
        patch.object(
            mod, "_fetch_live_daily_rows", AsyncMock(return_value=[fill_row])
        ) as fetch,
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_save_order_fill", AsyncMock(return_value=107)) as m_fill,
        patch.object(
            mod,
            "_create_trade_journal_for_buy",
            AsyncMock(return_value={"journal_id": 64}),
        ),
        patch.object(mod, "_link_journal_to_fill", AsyncMock()),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert fetch.await_args.kwargs["order_trade_date"] == datetime.date(2026, 6, 9)
    assert out["verdict"] == "filled"
    assert out["action"] == "booked_filled"
    assert float(m_fill.await_args.kwargs["price"]) == 126000.0
    assert float(m_fill.await_args.kwargs["quantity"]) == 2.0
    assert upd.call_args.kwargs["status"] == "filled"
    assert upd.call_args.kwargs["filled_qty"] == Decimal("2")


@pytest.mark.asyncio
async def test_duplicated_pagination_rows_do_not_double_book():
    # (d) 실측 페이지네이션 중복(모든 행 2회) — fill_evidence._dedupe_rows 가
    # 보호함을 커널 경유로 회귀 고정 (2가 4로 이중계상되면 안 됨).
    fill_row = _broker_row(tot_ccld_qty="2", rmn_qty="0", avg_prvs="126000")
    rows = [fill_row, dict(fill_row)]
    now = datetime.datetime(2026, 6, 10, 9, 3, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_save_order_fill", AsyncMock(return_value=107)) as m_fill,
        patch.object(
            mod,
            "_create_trade_journal_for_buy",
            AsyncMock(return_value={"journal_id": 64}),
        ),
        patch.object(mod, "_link_journal_to_fill", AsyncMock()),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()),
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["verdict"] == "filled"
    assert float(m_fill.await_args.kwargs["quantity"]) == 2.0  # 4가 아침


@pytest.mark.asyncio
async def test_cancel_confirm_row_marks_cancelled_via_orgn_odno():
    # (e) 취소확인 행(신규 odno + orgn_odno == 원주문 + '매수취소') → cancelled.
    # 브로커 취소 증거는 시간 가드 불요 — NXT 마감 전이라도 즉시.
    rows = [
        _broker_row(rmn_qty="0"),
        _broker_row(
            odno="0029999999",
            orgn_odno="0029287200",
            sll_buy_dvsn_cd_name="매수취소",
            cncl_cfrm_qty="2",
            rmn_qty="0",
        ),
    ]
    now = datetime.datetime(2026, 6, 9, 16, 0, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as upd,
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()) as conv,
    ):
        out = await mod._reconcile_one_ledger_row(_ledger_row(), dry_run=False)
    assert out["verdict"] == "cancelled"
    assert out["action"] == "marked_cancelled"
    upd.assert_awaited_once()
    assert upd.call_args.kwargs["status"] == "cancelled"
    # ROB-719 gap C: cancel evidence converges the rung in the same pass.
    conv.assert_awaited_once()
    assert conv.await_args.kwargs["ledger_status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [Decimal("0"), Decimal("2")])
async def test_terminal_only_defers_fill_without_writers(booked):
    row = _ledger_row()
    row.filled_qty = booked
    fill = _broker_row(tot_ccld_qty="2", rmn_qty="0", avg_prvs="126000")
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=[fill])),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as update,
        patch.object(mod, "_save_order_fill", AsyncMock(return_value=107)) as save,
        patch.object(
            mod,
            "_create_trade_journal_for_buy",
            AsyncMock(return_value={"journal_id": 64}),
        ) as buy,
        patch.object(mod, "_link_journal_to_fill", AsyncMock()),
        patch.object(mod, "_close_journals_on_sell", AsyncMock()) as sell,
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()) as converge,
    ):
        out = await mod._reconcile_one_ledger_row(
            row, dry_run=False, scope="terminal_only"
        )
    assert out["action"] == "deferred_fill_booking"
    assert out["requires_session_reconcile"] is True
    assert out["delta_qty"] == float(Decimal("2") - booked)
    assert out["new_status"] == "filled"
    for writer in (update, save, buy, sell, converge):
        writer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["full", "terminal_only"])
async def test_scope_expiry_writes_and_converges(scope):
    rows = [_broker_row(rjct_qty="2", rmn_qty="0")]
    now = datetime.datetime(2026, 6, 9, 20, 5, tzinfo=KST)
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=rows)),
        patch.object(mod, "now_kst", return_value=now),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as update,
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()) as converge,
    ):
        out = await mod._reconcile_one_ledger_row(
            _ledger_row(), dry_run=False, scope=scope
        )
    assert out["action"] == "marked_expired"
    assert update.await_args.kwargs["ledger_id"] == 19
    assert update.await_args.kwargs["status"] == "expired"
    converge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "booked,action",
    [(Decimal("0"), "booked_filled"), (Decimal("2"), "noop_already_booked")],
)
async def test_full_scope_preserves_fill_booking(booked, action, fake_order_session):
    row = _ledger_row()
    row.filled_qty = booked
    fake_order_session.get.return_value = row
    fill = _broker_row(tot_ccld_qty="2", rmn_qty="0", avg_prvs="126000")
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=[fill])),
        patch.object(mod, "_update_ledger_outcome", AsyncMock()) as update,
        patch.object(mod, "_save_order_fill", AsyncMock(return_value=107)) as save,
        patch.object(
            mod,
            "_create_trade_journal_for_buy",
            AsyncMock(return_value={"journal_id": 64}),
        ) as buy,
        patch.object(mod, "_link_journal_to_fill", AsyncMock()),
        patch.object(mod, "_converge_kis_proposal_rung", AsyncMock()),
    ):
        out = await mod._reconcile_one_ledger_row(row, dry_run=False, scope="full")
    assert out["action"] == action
    update.assert_awaited_once()
    assert save.await_count == (1 if booked == 0 else 0)
    assert buy.await_count == (1 if booked == 0 else 0)


@pytest.mark.asyncio
async def test_terminal_only_kernel_reports_deferral_and_runs_prepasses():
    row = _ledger_row()
    fill = _broker_row(tot_ccld_qty="2", rmn_qty="0", avg_prvs="126000")
    with (
        patch.object(mod, "_fetch_live_daily_rows", AsyncMock(return_value=[fill])),
        patch.object(mod, "_list_open_ledger_rows", AsyncMock(return_value=[row])),
        patch.object(mod, "_count_open_ledger_rows", AsyncMock(return_value=1)),
        patch.object(mod, "_count_beyond_reach_ledger_rows", AsyncMock(return_value=0)),
        patch.object(
            mod, "_repair_terminal_kis_proposal_projections", AsyncMock(return_value={})
        ) as repair,
        patch.object(
            mod, "run_resting_rung_sweep", AsyncMock(return_value={})
        ) as sweep,
    ):
        out = await mod.kis_live_reconcile_orders_impl(
            dry_run=False, scope="terminal_only"
        )
    assert out["scope"] == "terminal_only"
    assert out["counts"]["deferred_fill_booking"] == 1
    assert out["reconciled"][0]["action"] == "deferred_fill_booking"
    repair.assert_awaited_once()
    sweep.assert_awaited_once_with(dry_run=False)

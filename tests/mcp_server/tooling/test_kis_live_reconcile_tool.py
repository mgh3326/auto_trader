# tests/mcp_server/tooling/test_kis_live_reconcile_tool.py
import pytest


def _ledger_row(**changes):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    values = {
        "id": 7,
        "order_no": "123",
        "symbol": "005930",
        "side": "sell",
        "trade_date": datetime(2026, 12, 3, tzinfo=UTC),
        "created_at": datetime(2026, 12, 3, tzinfo=UTC),
        "instrument_type": "equity_kr",
        "account_mode": "kis_live",
        "broker": "kis",
        "fee": 0,
        "currency": "KRW",
        "filled_qty": None,
        "journal_id": None,
        "exit_reason": None,
        "reason": "intent_gateway:42fa2d83-cff8-4b25-9b77-bdb6c8e65465",
        "correlation_id": "live:kis_live:sample",
        "idempotency_key": "e1-child",
    }
    return SimpleNamespace(**(values | changes))


def test_origin_filter_correlates_order_lookup_to_the_ledger_row():
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from app.models.review import KISLiveOrderLedger
    from app.services.brokers.kis.reconcile_origin import manual_review_expression

    sql = str(
        select(KISLiveOrderLedger.id)
        .where(manual_review_expression())
        .compile(dialect=postgresql.dialect())
    )
    # The child lookup must compare against the outer row, rather than another
    # independent ledger scan that would let one collision hold every row.
    assert sql.count("FROM review.kis_live_order_ledger") == 1
    assert "execution_child_requests.created_at <=" in sql
    assert "execution_intents.symbol = review.kis_live_order_ledger.symbol" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["full", "terminal_only"])
@pytest.mark.parametrize("fill,cancel", [("4", "Y"), ("10", "N"), ("0", "Y")])
async def test_e1_live_reconcile_requires_manual_without_booking_or_terminalizing(
    monkeypatch, scope, fill, cancel
):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger

    evidence = [
        {
            "odno": "123",
            "ord_qty": "10",
            "tot_ccld_qty": fill,
            "avg_prvs": "70000",
            "cncl_yn": cancel,
        }
    ]
    fetch = AsyncMock(return_value=evidence)
    save = AsyncMock(return_value=44)
    update = AsyncMock()
    monkeypatch.setattr(ledger, "_fetch_live_daily_rows", fetch)
    monkeypatch.setattr(ledger, "_save_order_fill", save)
    monkeypatch.setattr(ledger, "_update_ledger_outcome", update)
    monkeypatch.setattr(
        ledger,
        "_close_journals_on_sell",
        AsyncMock(
            return_value={
                "journals_closed": 1,
                "closed_ids": [55],
                "total_pnl_pct": 2.0,
            }
        ),
    )
    monkeypatch.setattr(
        ledger, "_converge_kis_proposal_rung", AsyncMock(return_value=None)
    )

    result = await ledger._reconcile_one_ledger_row(
        _ledger_row(), dry_run=False, scope=scope
    )
    assert result["action"] == "requires_manual_review"
    assert result["reason"] == "requires_manual_review"
    assert result["requires_manual_review"] is True
    fetch.assert_not_awaited()
    save.assert_not_awaited()
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,key",
    [("manual order", "manual-key"), (None, "manual-key"), ("manual order", None)],
)
async def test_proven_non_e1_kis_reconcile_keeps_existing_partial_booking(
    monkeypatch, reason, key
):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger

    class NonE1Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            from types import SimpleNamespace

            return SimpleNamespace(scalar_one_or_none=lambda: False)

    evidence = [
        {"odno": "123", "ord_qty": "10", "tot_ccld_qty": "4", "avg_prvs": "70000"}
    ]
    save, update = AsyncMock(return_value=44), AsyncMock()
    monkeypatch.setattr(ledger, "_order_session_factory", lambda: NonE1Session)
    monkeypatch.setattr(
        ledger, "_fetch_live_daily_rows", AsyncMock(return_value=evidence)
    )
    monkeypatch.setattr(ledger, "_save_order_fill", save)
    monkeypatch.setattr(ledger, "_update_ledger_outcome", update)
    monkeypatch.setattr(
        ledger,
        "_close_journals_on_sell",
        AsyncMock(
            return_value={
                "journals_closed": 1,
                "closed_ids": [55],
                "total_pnl_pct": 2.0,
            }
        ),
    )
    monkeypatch.setattr(
        ledger, "_converge_kis_proposal_rung", AsyncMock(return_value=None)
    )

    result = await ledger._reconcile_one_ledger_row(
        _ledger_row(reason=reason, idempotency_key=key), dry_run=False
    )
    assert result["action"] == "booked_partial"
    assert save.await_args.kwargs["quantity"] == 4.0
    assert update.await_args.kwargs["status"] == "partial"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,key", [(None, None), ("manual order", "manual-key")])
async def test_unknown_origin_is_not_automatically_reconciled(monkeypatch, reason, key):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger

    entered = []

    class UnavailableSession:
        async def __aenter__(self):
            entered.append(True)
            raise ConnectionError("cannot establish ledger origin")

        async def __aexit__(self, *_args):
            return None

    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(ledger, "_order_session_factory", lambda: UnavailableSession)
    monkeypatch.setattr(ledger, "_fetch_live_daily_rows", fetch)
    result = await ledger._reconcile_one_ledger_row(
        _ledger_row(reason=reason, idempotency_key=key), dry_run=False
    )
    assert result["action"] == "requires_manual_review"
    assert result["requires_manual_review"] is True
    assert bool(entered) is (reason is not None)
    fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", [True, None])
async def test_e1_child_match_or_missing_ledger_row_is_held(monkeypatch, lookup):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            from types import SimpleNamespace

            return SimpleNamespace(scalar_one_or_none=lambda: lookup)

    fetch = AsyncMock()
    monkeypatch.setattr(ledger, "_order_session_factory", lambda: Session)
    monkeypatch.setattr(ledger, "_fetch_live_daily_rows", fetch)
    result = await ledger._reconcile_one_ledger_row(
        _ledger_row(reason="manual", idempotency_key=None, order_no="00000123"),
        dry_run=False,
    )
    assert result["action"] == "requires_manual_review"
    assert result["requires_manual_review"] is True
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_review_count_survives_the_scan_limit(monkeypatch):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger

    manual = _ledger_row(reason="manual order", idempotency_key="manual-key")
    manual._auto_reconcile_held = False
    monkeypatch.setattr(ledger, "_count_open_ledger_rows", AsyncMock(return_value=2))
    monkeypatch.setattr(
        ledger, "_count_beyond_reach_ledger_rows", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        ledger, "_count_manual_review_ledger_rows", AsyncMock(return_value=(1, 1))
    )
    monkeypatch.setattr(
        ledger, "_list_open_ledger_rows", AsyncMock(return_value=[manual])
    )
    monkeypatch.setattr(
        ledger,
        "_reconcile_one_ledger_row",
        AsyncMock(
            return_value={
                "verdict": "partial",
                "action": "booked_partial",
            }
        ),
    )
    monkeypatch.setattr(
        ledger, "_repair_terminal_kis_proposal_projections", AsyncMock(return_value={})
    )
    monkeypatch.setattr(ledger, "run_resting_rung_sweep", AsyncMock(return_value={}))

    result = await ledger.kis_live_reconcile_orders_impl(dry_run=False, limit=1)
    assert result["counts"]["requires_manual_review"] == 1
    assert result["counts"]["partial"] == 1
    assert result["candidate_scan"]["open_total"] == 1
    assert result["candidate_scan"]["scanned"] == 1
    assert result["candidate_scan"]["manual_review_open"] == 1
    assert result["candidate_scan"]["total_open_including_manual_review"] == 2


@pytest.mark.asyncio
async def test_held_kis_sibling_blocks_terminal_proposal_projection(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import kis_live_ledger as ledger
    from app.services import order_proposals

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    transition = AsyncMock()
    service = SimpleNamespace(
        find_unambiguous_evidence_rung_id=AsyncMock(return_value=1),
        record_fill_evidence_for_rung=transition,
    )
    monkeypatch.setattr(ledger, "_order_session_factory", lambda: Session)
    monkeypatch.setattr(order_proposals, "OrderProposalsService", lambda _db: service)
    monkeypatch.setattr(
        ledger, "rung_has_manual_kis_evidence", AsyncMock(return_value=True)
    )
    outcome = await ledger._converge_kis_proposal_rung(
        _ledger_row(reason="manual order", idempotency_key="manual-key"),
        ledger_status="cancelled",
        filled_qty=None,
    )
    assert outcome["requires_manual_review"] is True
    assert outcome["converged"] is False
    transition.assert_not_awaited()


@pytest.mark.unit
def test_reconcile_tool_name_registered():
    from app.mcp_server.tooling.orders_kis_variants import KIS_LIVE_ORDER_TOOL_NAMES

    assert "kis_live_reconcile_orders" in KIS_LIVE_ORDER_TOOL_NAMES


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reconcile_tool_delegates_to_impl():
    from unittest.mock import AsyncMock, patch

    from app.mcp_server.tooling import orders_kis_variants as v

    with patch(
        "app.mcp_server.tooling.kis_live_ledger.kis_live_reconcile_orders_impl",
        new=AsyncMock(return_value={"success": True, "counts": {}}),
    ) as mock_impl:
        out = await v._reconcile_orders_variant(
            symbol="035420",
            order_id=None,
            dry_run=True,
            limit=100,
            account_mode=None,
            account_type=None,
        )
    mock_impl.assert_awaited_once()
    assert out["success"] is True

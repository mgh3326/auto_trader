import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest


@pytest.mark.unit
@pytest.mark.asyncio
async def test_us_live_routes_to_accepted_only(monkeypatch):
    from app.mcp_server.tooling import order_execution as oe

    # execute_order가 broker accept(odno 반환)했다고 가정
    exec_result = {
        "rt_cd": "0",
        "odno": "US-ROUTE-1",
        "ovrs_excg_cd": "NASD",
        "output": {},
    }

    with (
        patch.object(oe, "_execute_order", new=AsyncMock(return_value=exec_result)),
        patch.object(oe, "_record_order_history", new=AsyncMock()),
        patch.object(oe, "_record_fill_and_journals", new=AsyncMock()) as m_legacy,
        patch(
            "app.mcp_server.tooling.live_order_ledger._record_live_order",
            new=AsyncMock(return_value={"fill_recorded": False, "ledger_id": 1}),
        ) as m_accept,
    ):
        result = await oe._execute_and_record(
            normalized_symbol="AAPL",
            side="buy",
            order_type="limit",
            order_quantity=2.0,
            price=190.0,
            market_type="equity_us",
            current_price=191.0,
            avg_price=0.0,
            dry_run_result={"price": 190.0, "quantity": 2.0, "estimated_value": 380.0},
            order_amount=380.0,
            reason="r",
            exit_reason=None,
            thesis="t",
            strategy="s",
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=None,
            indicators_snapshot=None,
            defensive_trim_ctx=None,
            order_error_fn=lambda *a, **k: None,
            is_mock=False,
        )

    m_accept.assert_awaited_once()  # accepted-only 경로
    m_legacy.assert_not_awaited()  # 선반영 경로 미사용
    assert result["fill_recorded"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_kr_live_still_routes_to_kis_ledger():
    from app.mcp_server.tooling import order_execution as oe

    exec_result = {"rt_cd": "0", "odno": "KR-1", "output": {}}
    with (
        patch.object(oe, "_execute_order", new=AsyncMock(return_value=exec_result)),
        patch.object(oe, "_record_order_history", new=AsyncMock()),
        patch(
            "app.mcp_server.tooling.kis_live_ledger._record_kis_live_order",
            new=AsyncMock(return_value={"fill_recorded": False}),
        ) as m_kr,
        patch(
            "app.mcp_server.tooling.live_order_ledger._record_live_order",
            new=AsyncMock(),
        ) as m_generic,
        patch.object(oe, "_record_fill_and_journals", new=AsyncMock()) as m_legacy,
    ):
        await oe._execute_and_record(
            normalized_symbol="005930",
            side="buy",
            order_type="limit",
            order_quantity=1.0,
            price=70000.0,
            market_type="equity_kr",
            current_price=70000.0,
            avg_price=0.0,
            dry_run_result={
                "price": 70000.0,
                "quantity": 1.0,
                "estimated_value": 70000.0,
            },
            order_amount=70000.0,
            reason="r",
            exit_reason=None,
            thesis=None,
            strategy=None,
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=None,
            indicators_snapshot=None,
            defensive_trim_ctx=None,
            order_error_fn=lambda *a, **k: None,
            is_mock=False,
        )
    m_kr.assert_awaited_once()  # 기존 KR ledger 경로 유지
    m_generic.assert_not_awaited()  # 제네릭 경로로 새지 않음
    m_legacy.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_order_performance_failure_does_not_change_accepted_order(monkeypatch):
    from app.mcp_server.tooling import kis_live_ledger
    from app.mcp_server.tooling import order_execution as oe

    expected = {"success": True, "ledger_id": 99}
    monkeypatch.setattr(
        oe,
        "_execute_order",
        AsyncMock(return_value={"rt_cd": "0", "odno": "KR-PERF-1", "output": {}}),
    )
    monkeypatch.setattr(oe, "_record_order_history", AsyncMock())
    monkeypatch.setattr(
        oe,
        "record_order_performance",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("telemetry down")),
    )
    monkeypatch.setattr(
        kis_live_ledger, "_record_kis_live_order", AsyncMock(return_value=expected)
    )

    result = await oe._execute_and_record(
        normalized_symbol="005930",
        side="buy",
        order_type="limit",
        order_quantity=1.0,
        price=70000.0,
        market_type="equity_kr",
        current_price=70000.0,
        avg_price=0.0,
        dry_run_result={"price": 70000.0, "quantity": 1.0, "estimated_value": 70000.0},
        order_amount=70000.0,
        reason="performance-test",
        exit_reason=None,
        thesis=None,
        strategy=None,
        target_price=None,
        stop_loss=None,
        min_hold_days=None,
        notes=None,
        indicators_snapshot=None,
        defensive_trim_ctx=None,
        order_error_fn=lambda *args, **kwargs: {},
        is_mock=False,
    )

    assert result == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dispatched_request_error_is_observed_as_uncertain(
    monkeypatch, caplog
) -> None:
    from app.mcp_server.tooling import order_execution as oe
    from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker

    async def dispatched_request_error(**kwargs):
        kwargs["send_outcome"].mark_dispatched()
        raise httpx.ConnectTimeout("send outcome unknown")

    monkeypatch.setattr(oe, "_execute_order", dispatched_request_error)

    with caplog.at_level(logging.INFO, logger="app.monitoring.execution_metrics"):
        with pytest.raises(oe.OrderSendOutcomeUnknown):
            await oe._execute_and_record(
                normalized_symbol="005930",
                side="buy",
                order_type="limit",
                order_quantity=1.0,
                price=70000.0,
                market_type="equity_kr",
                current_price=70000.0,
                avg_price=0.0,
                dry_run_result={
                    "price": 70000.0,
                    "quantity": 1.0,
                    "estimated_value": 70000.0,
                },
                order_amount=70000.0,
                reason="transport-metric-test",
                exit_reason=None,
                thesis=None,
                strategy=None,
                target_price=None,
                stop_loss=None,
                min_hold_days=None,
                notes=None,
                indicators_snapshot=None,
                defensive_trim_ctx=None,
                order_error_fn=lambda *args, **kwargs: {},
                is_mock=False,
                send_outcome=OrderSendOutcomeTracker(),
            )

    broker_accept = [
        record.getMessage()
        for record in caplog.records
        if "metric=execution_stage_total" in record.getMessage()
        and "stage=broker_accept" in record.getMessage()
    ]
    assert len(broker_accept) == 1
    assert "outcome=uncertain" in broker_accept[0]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [200, 500])
async def test_p2_live_kr_preserves_verified_ack_without_accepting_5xx(
    monkeypatch, http_status
):
    from app.mcp_server.tooling import kis_live_ledger
    from app.mcp_server.tooling import order_execution as oe
    from app.services.brokers.kis.send_outcome import (
        OrderSendDisposition,
        OrderSendOutcomeTracker,
    )
    from app.services.kis_live_p2_dispatch import GATE, PilotDispatch, pilot_dispatch

    tracker = OrderSendOutcomeTracker()
    ledger = AsyncMock(
        return_value={"broker_status": "accepted", "order_id": "0000000001"}
    )
    monkeypatch.setattr(kis_live_ledger, "_record_kis_live_order", ledger)
    monkeypatch.setattr(oe, "_record_order_history", AsyncMock())
    monkeypatch.setenv(GATE, "true")

    async def fake_transport(**kwargs):
        outcome = kwargs["send_outcome"]
        outcome.mark_dispatched()
        outcome.mark_http_response(http_status)
        outcome.mark_accepted()
        return {"rt_cd": "0", "odno": "0000000001", "krx_fwdg_ord_orgno": "99999"}

    monkeypatch.setattr(oe, "_execute_order", fake_transport)
    args = {
        "normalized_symbol": "005930",
        "side": "buy",
        "order_type": "limit",
        "order_quantity": 1.0,
        "price": 70000.0,
        "market_type": "equity_kr",
        "current_price": 70000.0,
        "avg_price": 0.0,
        "dry_run_result": {"price": 70000.0, "quantity": 1.0},
        "order_amount": 70000.0,
        "reason": "test",
        "exit_reason": None,
        "thesis": "test",
        "strategy": "kis_live_p2_nxt",
        "target_price": None,
        "stop_loss": None,
        "min_hold_days": None,
        "notes": None,
        "indicators_snapshot": None,
        "defensive_trim_ctx": None,
        "order_error_fn": lambda *a: {},
        "is_mock": False,
        "send_outcome": tracker,
    }
    dispatch = PilotDispatch("005930", "buy", 70000, AsyncMock(), account_ref="a" * 64)
    with pilot_dispatch(dispatch, confirm=True):
        if http_status == 500:
            with pytest.raises(oe.OrderSendOutcomeUnknown):
                await oe._execute_and_record(**args)
        else:
            assert (await oe._execute_and_record(**args))["order_id"] == "0000000001"

    if http_status == 500:
        ledger.assert_not_awaited()
        assert tracker.disposition is OrderSendDisposition.UNKNOWN
    else:
        ledger.assert_awaited_once()
        assert tracker.disposition is OrderSendDisposition.ACCEPTED

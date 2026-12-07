from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from app.core.config import settings
from app.mcp_server.tooling import candidate_scoring_registration as tool
from app.services.candidate_scoring import level_plans

RUN_ID = UUID("22222222-2222-4222-8222-222222222222")


class PlanDb:
    async def scalar(self, _statement):
        return True


def board_row(symbol="A"):
    return {"symbol": symbol, "row_kind": "new_entry"}


def derived_plan(side):
    return {
        "symbol": "A",
        "market": "kr",
        "plan_id": 19,
        "plan_version": 4,
        "side": side,
        "row_kind": "new_entry",
        "state": "active",
        "reason_code": "level_ready",
        "account_type": "mock",
        "mock_only": True,
        "trigger": {"kind": "price_at_or_below", "params": {"price": "10.00"}},
        "order_price": {
            "method": "limit_zone",
            "lower_bound": "9.50",
            "upper_bound": "10.00",
            "params": {"tick_size": "0.01"},
        },
        "quantity": "2.000",
        "notional": "20.00",
        "stop_price": "8.75",
        "sell_target_price": "12.50",
        "invalidation_price": "8.50",
        "support_price": "9.00",
        "resistance_price": "12.00",
        "valid_until": "2026-12-31T00:00:00+00:00",
        "data_cutoff": "2026-12-06T06:00:00+00:00",
        "long_horizon": {
            "judgement": "hold",
            "thesis_state": "intact",
            "next_review_date": "2026-12-20",
        },
        "held": {"decision": "hold", "reason": "thesis_intact", "quantity": {}},
    }


@pytest.mark.asyncio
async def test_mcp_buy_and_sell_rows_only_receive_their_own_plan(monkeypatch):
    run = {
        "run_id": str(RUN_ID),
        "market": "kr",
        "venue": "KRX",
        "buy": [board_row()],
        "sell": [board_row()],
        "horizons": [20, 60],
        "required_buy_factors": ["price_trend"],
    }
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(tool, "read_run", lambda *_: _return(run))
    monkeypatch.setattr(
        tool,
        "candidates_with_status",
        lambda _db, _market, stored, _limit: _return(
            {
                **stored,
                "buy": stored["buy"],
                "sell": stored["sell"],
                "scoring_status": {},
            }
        ),
    )

    @asynccontextmanager
    async def session():
        yield PlanDb()

    monkeypatch.setattr(tool, "AsyncSessionLocal", session)
    monkeypatch.setattr(
        level_plans,
        "read_derived_for_run",
        lambda *_: _return([derived_plan("buy")]),
    )

    result = await tool.get_candidate_scoring("kr")

    assert result["buy"][0]["level_plan"]["side"] == "buy"
    assert result["buy"][0]["level_plan_reason"] is None
    assert result["sell"][0]["level_plan"] is None
    assert result["sell"][0]["level_plan_reason"] == "no_reduce_plan"


@pytest.mark.asyncio
async def test_mcp_reduce_plan_uses_compact_exact_projection(monkeypatch):
    run = {
        "run_id": str(RUN_ID),
        "market": "kr",
        "venue": "KRX",
        "buy": [],
        "sell": [board_row()],
    }
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(tool, "read_run", lambda *_: _return(run))
    monkeypatch.setattr(
        tool,
        "candidates_with_status",
        lambda _db, _market, stored, _limit: _return(
            {"buy": stored["buy"], "sell": stored["sell"], "scoring_status": {}}
        ),
    )

    @asynccontextmanager
    async def session():
        yield PlanDb()

    monkeypatch.setattr(tool, "AsyncSessionLocal", session)
    monkeypatch.setattr(
        level_plans,
        "read_derived_for_run",
        lambda *_: _return([derived_plan("reduce")]),
    )

    result = await tool.get_candidate_scoring("kr")

    assert result["sell"][0]["level_plan"] == {
        "plan_id": 19,
        "plan_version": 4,
        "side": "reduce",
        "row_kind": "new_entry",
        "state": "active",
        "reason_code": "level_ready",
        "account_type": "mock",
        "mock_only": True,
        "trigger": {"kind": "price_at_or_below", "params": {"price": "10.00"}},
        "order_price": {
            "method": "limit_zone",
            "lower_bound": "9.50",
            "upper_bound": "10.00",
        },
        "quantity": "2.000",
        "notional": "20.00",
        "stop_price": "8.75",
        "sell_target_price": "12.50",
        "invalidation_price": "8.50",
        "support_price": "9.00",
        "resistance_price": "12.00",
        "valid_until": "2026-12-31T00:00:00+00:00",
        "data_cutoff": "2026-12-06T06:00:00+00:00",
        "derived_after_cutoff": True,
        "judgement": "hold",
        "thesis_state": "intact",
        "next_review_date": "2026-12-20",
        "held": {"decision": "hold", "reason": "thesis_intact"},
    }
    assert result["sell"][0]["level_plan_reason"] is None


async def _return(value):
    return value

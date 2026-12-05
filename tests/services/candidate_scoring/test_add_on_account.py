"""Upbit add-on account effect, conflict and status, through a real build (hk 8467).

Hand-computed fixture: KRW cash 7,500,000 plus ETH 400,000, SOL 400,000,
XRP 1,500,000 and LINK 200,000 is a 10,000,000 account. Cost is 15 bp.
"""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.schemas.candidate_scoring import AddOnPlan
from tests.services.candidate_scoring.upbit_add_on_fixture import (
    BIDS,
    HELD,
    PLANS,
    REF,
    add_on_plans,
    book,
    build_upbit_run,
    loss_cut,
    reduce_plan,
)

pytestmark = pytest.mark.asyncio

# symbol: (weight before, weight after, cash after, invalidation loss)
EXPECTED = {
    # +0.1 at 3,900,000: cash 7,500,000 - 390,000 - 585
    # weight 800,000 / 10,009,415; loss 0.2 * 400,000 + 800,000 * 0.0015
    "KRW-ETH": ("4", "7.992475", "7109415", "81200"),
    # +1 at 195,000: cash - 195,000 - 292.5
    # weight 600,000 / 10,004,707.5; loss 3 * 20,000 + 600,000 * 0.0015
    "KRW-SOL": ("4", "5.997177", "7304707.5", "60900"),
    # +100 at 1,450: cash - 145,000 - 217.5
    # weight 1,650,000 / 10,004,782.5; loss 1100 * 150 + 1,650,000 * 0.0015
    "KRW-XRP": ("15", "16.492113", "7354782.5", "167475"),
    # +5 at 19,500: cash - 97,500 - 146.25
    # weight 300,000 / 10,002,353.75; loss 15 * 2,000 + 300,000 * 0.0015
    "KRW-LINK": ("2", "2.999294", "7402353.75", "30450"),
}


def _six(value):
    return Decimal(value).quantize(Decimal("0.000001"))


async def test_statuses_and_hand_computed_account_effect(monkeypatch):
    run, _ = await build_upbit_run(monkeypatch)
    plans = add_on_plans(run)

    assert {symbol: plan["status"] for symbol, plan in plans.items()} == {
        "KRW-ETH": "ready",
        "KRW-SOL": "ready",
        "KRW-XRP": "held_by_weight",
        "KRW-LINK": "wait_quote_check",
    }
    for symbol, (before, after, cash_after, loss) in EXPECTED.items():
        plan = AddOnPlan.model_validate(plans[symbol])
        effect = plan.accounts[REF]
        assert Decimal(effect.weight_before_pct) == Decimal(before)
        assert _six(effect.weight_after_pct) == Decimal(after)
        assert Decimal(effect.cash_before) == Decimal("7500000")
        assert Decimal(effect.cash_after) == Decimal(cash_after)
        assert Decimal(effect.invalidation_loss) == Decimal(loss)
        assert plan.status_reason is None
        assert plan.conflict is None
        assert Decimal(plan.weight_cap.limit_pct) == 10
        assert plan.weight_cap.source == "portfolio.sector_cluster_cap_pct"
        assert Decimal(plan.cost_bps) == 15
        assert plan.plan.entry_price == PLANS[symbol][0]
        assert plan.plan.invalidation_price == PLANS[symbol][4]
    assert plans["KRW-LINK"]["quote_check"]["reason"] == "no_stored_book"
    assert plans["KRW-ETH"]["quote_check"]["state"] == "verified"
    # New entries stay apart from the add-on plan.
    assert all(
        "add_on_plan" not in row
        for board in ("buy", "sell")
        for row in run[board]
        if row.get("row_kind") != "add_on"
    )


@pytest.mark.parametrize(
    ("overrides", "symbol", "code", "values"),
    [
        pytest.param(
            {"books": [book("KRW-ETH", "3590000")]},
            "KRW-ETH",
            "plan_stop_breached",
            {"plan": "level_plan_buy", "level": "3600000", "best_bid": "3590000"},
            id="bid_below_buy_plan_invalidation",
        ),
        pytest.param(
            {
                "books": [book("KRW-XRP", "1415")],
                "reduce_plans": [reduce_plan("KRW-XRP", "1420", "1400")],
            },
            "KRW-XRP",
            "plan_stop_breached",
            {"plan": "level_plan_reduce", "level": "1420", "best_bid": "1415"},
            id="bid_below_held_plan_stop_outranks_weight",
        ),
        pytest.param(
            {"loss_cuts": [loss_cut("KRW-SOL", "210000")]},
            "KRW-SOL",
            "mechanical_loss_cut",
            {"stop_price": "210000", "run_price": "200000", "mode": "shadow"},
            id="recorded_loss_cut_above_run_price",
        ),
        pytest.param(
            {"falling": ("KRW-ETH",)},
            "KRW-ETH",
            "sell_board_reduce",
            {"threshold": "1/2"},
            id="same_run_sell_board",
        ),
    ],
)
async def test_exit_signal_records_both_sides(
    monkeypatch, overrides, symbol, code, values
):
    run, _ = await build_upbit_run(monkeypatch, **overrides)
    plan = AddOnPlan.model_validate(add_on_plans(run)[symbol])

    assert plan.status == "blocked_by_conflict"
    assert plan.conflict is not None
    assert [signal.code for signal in plan.conflict.add] == [
        "add_on_ranked",
        "level_plan_buy",
    ]
    assert plan.conflict.add[1].values == {
        "entry_price": PLANS[symbol][0],
        "quantity": PLANS[symbol][2],
        "invalidation_price": PLANS[symbol][4],
    }
    signal = next(item for item in plan.conflict.exit if item.code == code)
    assert values.items() <= signal.values.items()
    # The conflict names no winner and keeps the account effect.
    assert plan.accounts[REF].invalidation_loss is not None


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param(
            {"loss_cuts": [loss_cut("KRW-SOL", "200000")]},
            id="loss_cut_stop_not_above_price",
        ),
        pytest.param(
            {"books": [book("KRW-SOL", "170000", reasons=("stale_book",))]},
            id="stale_bid_is_no_stop_signal",
        ),
    ],
)
async def test_no_false_conflict(monkeypatch, overrides):
    run, _ = await build_upbit_run(monkeypatch, **overrides)
    plan = add_on_plans(run)["KRW-SOL"]
    assert plan["conflict"] is None
    assert plan["status"] != "blocked_by_conflict"


async def test_unexecutable_book_waits(monkeypatch):
    books = [
        book(symbol, bid, reasons=("spread_wide",)) for symbol, bid in BIDS.items()
    ]
    run, _ = await build_upbit_run(monkeypatch, books=books)
    plan = add_on_plans(run)["KRW-ETH"]
    assert plan["status"] == "wait_quote_check"
    assert plan["quote_check"]["reason"] == "book_not_executable"
    assert plan["quote_check"]["book_reasons"] == ["spread_wide"]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"cash": {}}, "cash_unknown"),
        ({"cash": {"KRW": None}}, "cash_unknown"),
        ({"reasons": ("duplicate_cash",)}, "cash_unknown"),
        ({"holdings_age": timedelta(days=3)}, "cash_stale"),
    ],
)
async def test_unknown_cash_is_null_with_a_reason(monkeypatch, overrides, reason):
    run, _ = await build_upbit_run(monkeypatch, **overrides)
    plans = add_on_plans(run)
    assert set(plans) == set(HELD)
    for plan in plans.values():
        effect = AddOnPlan.model_validate(plan).accounts[REF]
        assert effect.cash_before is None
        assert effect.cash_after is None
        assert effect.weight_before_pct is None
        assert effect.weight_after_pct is None
        assert effect.cash_before_reason == effect.cash_after_reason == reason
        assert effect.weight_before_reason == effect.weight_after_reason == reason
        # The loss at invalidation needs no cash.
        assert effect.invalidation_loss is not None
        assert (plan["status"], plan["status_reason"]) == (None, reason)


async def test_missing_buy_plan_has_no_quantity(monkeypatch):
    run, _ = await build_upbit_run(
        monkeypatch, plans={k: v for k, v in PLANS.items() if k != "KRW-SOL"}
    )
    plans = add_on_plans(run)
    plan = AddOnPlan.model_validate(plans["KRW-SOL"])
    effect = plan.accounts[REF]
    assert (plan.status, plan.status_reason) == (None, "no_add_on_plan")
    assert plan.plan.quantity is None
    assert Decimal(effect.weight_before_pct) == 4
    assert effect.cash_after is None
    assert effect.invalidation_loss is None
    assert effect.invalidation_loss_reason == "no_add_on_plan"
    assert plans["KRW-ETH"]["status"] == "ready"


async def test_insufficient_cash_is_not_ready(monkeypatch):
    large = {**PLANS, "KRW-SOL": ("195000", "190000", "30", "175000", "180000")}
    run, _ = await build_upbit_run(monkeypatch, cash={"KRW": "4000000"}, plans=large)
    plan = AddOnPlan.model_validate(add_on_plans(run)["KRW-SOL"])
    effect = plan.accounts[REF]
    # 4,000,000 - 30 * 195,000 * 1.0015
    assert Decimal(effect.cash_after) == Decimal("-1858775")
    assert effect.cash_after_reason == "insufficient_cash"
    assert effect.weight_after_pct is None
    assert (plan.status, plan.status_reason) == (None, "insufficient_cash")


async def test_unpriced_holding_leaves_weights_unknown(monkeypatch):
    held = {**HELD, "KRW-DUST": ("1", "5")}
    run, _ = await build_upbit_run(monkeypatch, held=held)
    plan = AddOnPlan.model_validate(add_on_plans(run)["KRW-XRP"])
    effect = plan.accounts[REF]
    assert effect.weight_before_pct is None
    assert effect.weight_before_reason == "holding_price_missing"
    assert effect.unpriced_holdings == ["KRW-DUST"]
    assert Decimal(effect.cash_after) == Decimal("7354782.5")
    assert (plan.status, plan.status_reason) == (None, "holding_price_missing")

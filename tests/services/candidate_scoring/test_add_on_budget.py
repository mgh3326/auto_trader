"""An add-on budget uses the account comparison's actual verdict."""

from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction

import pytest

from app.schemas.candidate_scoring import AddOnComparison
from app.services.candidate_scoring.add_on_budget import (
    AccountCash,
    EntryLevels,
    PlanLoss,
    RiskCaps,
    size_add_on,
)
from app.services.candidate_scoring.add_ons import (
    AccountHoldings,
    AddOnInputs,
    OpenOrderExposure,
    compare_accounts,
)
from app.services.trading_policy_service import load_trading_policy

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 2, tzinfo=UTC)
ACCOUNT = "account"
SYMBOL = "005930"
LEVELS = EntryLevels(Decimal(100), Decimal(99), Decimal(95))


@pytest.mark.parametrize(
    ("available", "symbol_cap", "sector_cap", "budget", "binding"),
    [
        (1000, 2000, 3000, 500_000, "account_available_cash"),
        (2000, 1000, 3000, 500_000, "symbol_remaining_cap"),
        (2000, 3000, 1000, 500_000, "sector_remaining_cap"),
        (2000, 3000, 4000, 52, "estimated_loss_budget"),
    ],
)
def test_names_each_binding_limit(available, symbol_cap, sector_cap, budget, binding):
    sizing = size_add_on(
        "kr",
        AccountCash(Decimal(available), Decimal(0)),
        RiskCaps(Fraction(symbol_cap), Fraction(sector_cap)),
        LEVELS,
        PlanLoss(Fraction(budget), Fraction(), Decimal(20)),
    )
    assert sizing["blockers"] == []
    assert Decimal(sizing["total_cap"]) == 1000
    assert Decimal(sizing["amount"]) == 995
    assert Decimal(sizing["first_quantity"]) == Decimal(sizing["second_quantity"]) == 5
    assert sizing["binding_constraints"] == [binding]


@pytest.mark.parametrize("reserved", [0, 260_000, 510_000])
def test_first_and_second_tranche_share_the_budget(reserved):
    policy_pct = load_trading_policy().daily_plan.add_on_estimated_loss_budget_pct
    budget = Fraction(100_000_000) * Fraction(str(policy_pct)) / 100
    sizing = size_add_on(
        "kr",
        AccountCash(Decimal(100_000_000), Decimal(0)),
        RiskCaps(Fraction(100_000_000), Fraction(100_000_000)),
        LEVELS,
        PlanLoss(budget, Fraction(reserved), Decimal(20)),
    )
    assert Decimal(sizing["estimated_loss_budget"]) == 500_000
    assert Decimal(sizing["estimated_loss_per_unit"]) == Decimal("5.2")
    first, second = (Decimal(sizing[k]) for k in ("first_quantity", "second_quantity"))
    assert first + second == max(budget - reserved, 0) // Fraction("5.2")
    assert first >= second and first - second <= 1
    assert Decimal(sizing["estimated_loss"]) == (first + second) * Decimal("5.2")
    assert sizing["second_condition"] == {
        "price_at_or_below": "99",
        "requires_first_fill": True,
        "requires_unchanged_thesis": True,
    }


def test_no_stop_blocks_a_funded_plan():
    sizing = size_add_on(
        "kr",
        AccountCash(Decimal(1000), Decimal(0)),
        RiskCaps(Fraction(1000), Fraction(1000)),
        None,
        PlanLoss(Fraction(500), Fraction()),
        basis_blocker="stop_basis_unknown",
    )
    assert (sizing["amount"], sizing["blockers"]) == ("0", ["stop_basis_unknown"])


@pytest.mark.parametrize(
    ("floor", "add_score", "new_score", "reason"),
    [
        (Decimal("-8"), "3/4", "1/4", "at_or_below_no_add_floor"),
        (None, "3/4", "7/8", "new_buy_higher_or_tied"),
        (None, "1/4", "1/8", "cash_higher_or_tied"),
        (None, "3/4", "1/4", "reservation_unknown"),
    ],
)
def test_comparison_precedes_sizing_and_other_account_cannot_fund(
    floor, add_score, new_score, reason
):
    inputs = AddOnInputs(
        accounts={
            ACCOUNT: AccountHoldings(
                NOW, True, {SYMBOL: {"quantity": "1", "average_cost": "100"}}
            )
        },
        evidence={SYMBOL: {"close": "92"}},
        no_add_floor_pct=floor,
        discovered_buys={"000660"},
        market="kr",
        cash={"other": AccountCash(Decimal(1000), Decimal(0))},
        levels={SYMBOL: LEVELS},
    )
    ranked = [
        {"symbol": SYMBOL, "rank": 1, "buy_strength": add_score},
        {"symbol": "000660", "rank": 2, "buy_strength": new_score},
    ]
    comparison = AddOnComparison.model_validate(
        compare_accounts(ranked, inputs, NOW, 7)
    )
    outcome = comparison.accounts[ACCOUNT].add_ons[SYMBOL]
    assert (outcome.add_on, outcome.reason) == (0, reason)
    if reason == "reservation_unknown":
        assert outcome.sizing is not None
        assert outcome.sizing.orderable_cash is None
    else:
        assert outcome.sizing is None


def test_scoring_reports_account_exposure_and_concurrent_risk():
    other_symbol = "000660"
    inputs = AddOnInputs(
        accounts={ACCOUNT: AccountHoldings(NOW, True, {SYMBOL: {"quantity": "1"}})},
        evidence={
            SYMBOL: {
                "close": "100",
                "post_add_concentration": {ACCOUNT: {"symbol_notional": "100"}},
            }
        },
        market="kr",
        cash={ACCOUNT: AccountCash(orderable=Decimal(1000), reserved=Decimal(250))},
        caps={(ACCOUNT, SYMBOL): RiskCaps(Fraction(1000), Fraction(1000))},
        levels={SYMBOL: LEVELS},
        loss_budgets={ACCOUNT: Fraction(50)},
        open_orders={
            ACCOUNT: {
                SYMBOL: OpenOrderExposure(Fraction(200), Fraction(100), Fraction(20)),
                other_symbol: OpenOrderExposure(Fraction(50), Fraction(), Fraction(40)),
            }
        },
    )
    comparison = AddOnComparison.model_validate(
        compare_accounts(
            [{"symbol": SYMBOL, "rank": 1, "buy_strength": "3/4"}], inputs, NOW, 7
        )
    ).accounts[ACCOUNT]
    sizing = comparison.add_ons[SYMBOL].sizing
    assert sizing is not None
    assert sizing.estimated_loss_per_unit == "6.2"
    assert sizing.first_quantity == sizing.second_quantity == "2"
    assert sizing.reserved_estimated_loss == "20"
    assert sizing.orderable_cash == "1000"
    assert comparison.portfolio is not None
    exposure = comparison.portfolio.symbol_exposure[SYMBOL]
    assert (exposure.holdings_notional, exposure.open_buy_notional) == ("100", "200")
    assert (exposure.open_sell_notional, exposure.total_notional) == ("100", "300")
    assert comparison.portfolio.aggregate_estimated_loss == "84.8"


def test_updated_orderable_cash_sizes_next_run_without_using_valuation_cash():
    inputs = AddOnInputs(
        accounts={ACCOUNT: AccountHoldings(NOW, True, {SYMBOL: {"quantity": "1"}})},
        evidence={SYMBOL: {"close": "100"}},
        market="kr",
        caps={(ACCOUNT, SYMBOL): RiskCaps(Fraction(1000), Fraction(1000))},
        levels={SYMBOL: LEVELS},
        loss_budgets={ACCOUNT: Fraction(500)},
        open_orders={ACCOUNT: {}},
    )
    ranked = [{"symbol": SYMBOL, "rank": 1, "buy_strength": "3/4"}]
    for orderable, expected_amount, expected_reason in [
        (None, "0", "cash_unknown"),
        (Decimal(100), "100", None),
        (Decimal(200), "199", None),
    ]:
        inputs.cash[ACCOUNT] = AccountCash(
            orderable=orderable, reserved=Decimal(0), settled=Decimal(1000)
        )
        run = AddOnComparison.model_validate(compare_accounts(ranked, inputs, NOW, 7))
        outcome = run.accounts[ACCOUNT].add_ons[SYMBOL]
        assert outcome.sizing is not None
        assert (outcome.sizing.amount, outcome.reason) == (
            expected_amount,
            expected_reason,
        )

"""An add-on budget uses the account comparison's actual verdict."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.schemas.candidate_scoring import AddOnComparison
from app.services.candidate_scoring.add_on_budget import (
    AccountCash,
    EntryLevels,
    RiskCaps,
)
from app.services.candidate_scoring.add_ons import (
    AccountHoldings,
    AddOnInputs,
    compare_accounts,
)

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 2, tzinfo=UTC)
ACCOUNT = "account"
OTHER = "other"
SYMBOL = "005930"
LEVELS = EntryLevels(Decimal(3), Decimal(2), Decimal(1))


def _outcome(*, cash=None, caps=None, floor=None, add_score="3/4", new_score="1/4"):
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
        cash=cash or {},
        caps=caps or {},
        levels={SYMBOL: LEVELS},
    )
    ranked = [
        {"symbol": SYMBOL, "rank": 1, "buy_strength": add_score},
        {"symbol": "000660", "rank": 2, "buy_strength": new_score},
    ]
    comparison = AddOnComparison.model_validate(
        compare_accounts(ranked, inputs, NOW, 7)
    )
    return comparison.accounts[ACCOUNT].add_ons[SYMBOL]


@pytest.mark.parametrize(
    ("available", "symbol_cap", "sector_cap", "loss_cap", "binding"),
    [
        (10, 20, 30, 40, "account_available_cash"),
        (20, 10, 30, 40, "symbol_remaining_cap"),
        (20, 30, 10, 40, "sector_remaining_cap"),
        (20, 30, 40, 10, "loss_limit_cap"),
    ],
)
def test_names_each_binding_limit(available, symbol_cap, sector_cap, loss_cap, binding):
    outcome = _outcome(
        cash={
            ACCOUNT: AccountCash(Decimal(available + 5), Decimal(5)),
            OTHER: AccountCash(Decimal(1000), Decimal(0)),
        },
        caps={
            (ACCOUNT, SYMBOL): RiskCaps(
                Decimal(symbol_cap), Decimal(sector_cap), Decimal(loss_cap)
            )
        },
    )
    sizing = outcome.sizing
    assert sizing is not None
    assert sizing.total_cap == "10"
    assert sizing.amount == "9"
    assert sizing.first_quantity == "3"
    assert sizing.first_price == "3"
    assert sizing.second_condition is not None
    assert sizing.second_condition.model_dump() == {
        "price_at_or_below": "2",
        "requires_first_fill": True,
        "requires_unchanged_thesis": True,
    }
    assert sizing.invalidation == "1"
    assert sizing.binding_constraints == [binding]
    assert outcome.reason is None


def test_other_account_cannot_supply_cash_or_reservations():
    outcome = _outcome(
        cash={OTHER: AccountCash(Decimal(1000), Decimal(0))},
        caps={(ACCOUNT, SYMBOL): RiskCaps(Decimal(100), Decimal(100), Decimal(100))},
    )
    assert outcome.add_on == 0
    assert outcome.reason == "reservation_unknown"
    assert outcome.sizing is not None
    assert outcome.sizing.amount == "0"
    assert outcome.sizing.settled_cash is None
    assert outcome.sizing.reserved_notional is None


def test_loss_cap_undefined_closes_an_otherwise_funded_row():
    outcome = _outcome(
        cash={ACCOUNT: AccountCash(Decimal(10), Decimal(0))},
        caps={(ACCOUNT, SYMBOL): RiskCaps(Decimal(100), Decimal(100))},
    )
    assert (outcome.add_on, outcome.reason) == (0, "loss_cap_undefined")
    assert outcome.sizing is not None
    assert outcome.sizing.amount == "0"
    assert outcome.sizing.total_cap is None


@pytest.mark.parametrize(
    ("floor", "add_score", "new_score", "reason"),
    [
        (Decimal("-8"), "3/4", "1/4", "at_or_below_no_add_floor"),
        (None, "3/4", "7/8", "new_buy_higher_or_tied"),
        (None, "1/4", "1/8", "cash_higher_or_tied"),
    ],
)
def test_closed_comparison_reason_takes_precedence(floor, add_score, new_score, reason):
    outcome = _outcome(floor=floor, add_score=add_score, new_score=new_score)
    assert (outcome.add_on, outcome.reason) == (0, reason)
    assert outcome.sizing is None

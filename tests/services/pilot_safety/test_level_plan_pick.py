"""Pure checks of --level-plan-id: closed reasons, in order, no database."""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app.services.level_plans.vocabulary import live_batch_predicate
from app.services.pilot_safety.level_plan_pick import (
    PLAN_ROW_SQL,
    LevelPlanRefused,
    check_plan,
    select_level_plan,
)

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=KST)
SYMBOLS = ("005930", "000270")


def _row(**overrides):
    row = {
        "id": 42,
        "market": "kr_nxt",
        "symbol": "000270",
        "plan_version": 3,
        "state": "active",
        "side": "buy",
        "mock_only": False,
        "account_type": "live",
        "valid_until": NOW + timedelta(hours=2),
        "batch_id": 7,
        "scoring_run_id": "11111111-1111-4111-8111-111111111111",
        "observed_at": NOW,
    }
    row.update(overrides)
    return row


def _refusal(row, **kwargs):
    with pytest.raises(LevelPlanRefused) as caught:
        check_plan(
            row,
            market=kwargs.get("market", "kr_nxt"),
            pilot_symbols=SYMBOLS,
            now=kwargs.get("now", NOW),
            requested_id=42,
        )
    return caught.value.reason


def test_an_active_live_buy_is_picked_with_its_provenance():
    pick = check_plan(
        _row(), market="kr_nxt", pilot_symbols=SYMBOLS, now=NOW, requested_id=42
    )
    assert (pick.symbol, pick.plan_id, pick.plan_version, pick.batch_id) == (
        "000270",
        42,
        3,
        7,
    )
    assert pick.claim_tag() == {
        "level_plan_requested_id": 42,
        "level_plan_id": 42,
        "level_plan_version": 3,
        "level_plan_batch_id": 7,
        "level_plan_scoring_run_id": "11111111-1111-4111-8111-111111111111",
    }


def test_a_missing_row_is_refused_as_not_found():
    assert _refusal(None) == "plan_not_found"


def test_a_plan_from_another_market_is_refused():
    assert _refusal(_row(market="us_day"), market="kr_nxt") == "plan_market_mismatch"


def test_a_symbol_outside_the_locked_set_is_refused():
    assert _refusal(_row(symbol="999999")) == "symbol_outside_pilot_set"


@pytest.mark.parametrize("state", ["watch", "retired", "superseded"])
def test_a_plan_that_is_not_active_is_refused(state):
    assert _refusal(_row(state=state)) == "plan_not_active"


@pytest.mark.parametrize("side", ["reduce", None])
def test_a_sell_or_unknown_side_is_refused(side):
    assert _refusal(_row(side=side)) == "plan_not_buy"


def test_a_mock_plan_is_refused_as_not_live():
    assert _refusal(_row(mock_only=True, account_type="mock")) == "plan_not_live"
    assert _refusal(_row(account_type="mock")) == "plan_not_live"


def test_a_plan_without_an_expiry_is_refused():
    assert _refusal(_row(valid_until=None)) == "plan_expiry_unknown"


def test_an_expired_plan_is_refused_at_and_after_its_expiry():
    assert _refusal(_row(valid_until=NOW)) == "plan_expired"
    assert _refusal(_row(valid_until=NOW - timedelta(minutes=1))) == "plan_expired"


def test_reasons_are_checked_in_order_so_the_first_failure_is_reported():
    row = _row(symbol="999999", state="watch", valid_until=NOW)
    assert _refusal(row) == "symbol_outside_pilot_set"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, True, "42", 4.2, None])
async def test_a_plan_id_that_is_not_a_positive_integer_never_reaches_the_loader(bad):
    async def loader(plan_id):
        raise AssertionError("the loader must not run for an invalid id")

    with pytest.raises(LevelPlanRefused) as caught:
        await select_level_plan(
            bad,
            market="kr_nxt",
            pilot_symbols=SYMBOLS,
            now=NOW,
            loader=loader,
        )
    assert caught.value.reason == "plan_id_invalid"


def test_the_refusal_reason_must_be_a_closed_code():
    with pytest.raises(ValueError):
        LevelPlanRefused("some free text")


def test_the_read_is_one_select_on_the_live_plan_set():
    sql = str(PLAN_ROW_SQL)
    assert sql.lstrip().upper().startswith("WITH TARGET AS")
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE)\b", sql, re.IGNORECASE)
    assert live_batch_predicate("b") in sql
    assert "ORDER BY p.plan_version DESC, b.observed_at DESC, p.id DESC" in sql

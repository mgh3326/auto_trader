import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.candidate_scoring.inputs import HeldAccount
from app.services.level_plans.readers import SellReservations
from scripts import held_sell_plan_table as table

NOW = datetime(2026, 12, 2, 6, tzinfo=UTC)
SYMBOL = "005930"
ACCOUNT = "kis:test"
EMPTY = SellReservations(True, None)


@pytest.fixture
def plan():
    return {
        "symbol": SYMBOL,
        "side": "reduce",
        "state": "active",
        "reason_code": None,
        "plan_version": 3,
        "quote_currency": "KRW",
        "quantity": "8",
        "sell_target_price": "11000",
        "stop_price": "9000",
        "trigger": {"kind": "bid_target_or_stop", "params": {"min_bid_depth": "8"}},
        "order_price": {
            "method": "limit_at_bid",
            "lower_bound": "8910",
            "upper_bound": "11000",
        },
        "last_bar_at": (NOW - timedelta(days=1)).isoformat(),
        "expiry": (NOW + timedelta(days=1)).isoformat(),
        "held": {
            "quantity": {
                "reservation_state": "known",
                "accounts": [{"account_ref": ACCOUNT, "quantity": "10"}],
            },
            "take_profit": {"price_basis": "swing_resistance"},
            "stop": {"price_basis": "swing_support"},
        },
    }


def _account(ref=ACCOUNT, quantity="10"):
    return HeldAccount(
        ref, NOW - timedelta(minutes=2), True, {SYMBOL: Decimal(quantity)}
    )


def _report(plan, *, recent=EMPTY, older=EMPTY, accounts=None):
    batch = {"batch_id": 5, "plans": [plan]}
    return table.project_market(
        "kr", accounts or [_account()], batch, recent, older, NOW
    )


def test_resistance_plan_has_distinct_alternative_legs_without_double_subtraction(plan):
    report = _report(plan, recent=SellReservations(True, None, {SYMBOL: Decimal(2)}))
    [position] = report["positions"]
    assert position["decision"] == "partial_reduce"
    assert position["broker_sellable_quantity"] is None
    assert position["reserved_sell_quantity"] == "2"
    target, stop = report["sell_legs"]
    assert target["quantity"] == stop["quantity"] == "8"
    assert target["leg"] == "take_profit"
    assert target["price_basis"] == "resistance"
    assert target["target_limit"] == "11000"
    assert target["trigger"] == {
        "kind": "bid_at_or_above_target",
        "price": "11000",
        "min_bid_depth": "8",
    }
    assert stop["leg"] == "stop"
    assert stop["target_limit"] == "8910"
    assert stop["trigger"] == {"kind": "bid_at_or_below_stop", "price": "9000"}
    assert stop["price_as_of"] == plan["last_bar_at"]
    assert stop["expiry"] == plan["expiry"]


@pytest.mark.parametrize(
    ("recent", "older", "reason"),
    [
        (
            SellReservations(False, "sell_reservation_read_failed"),
            EMPTY,
            "sell_reservation_read_failed",
        ),
        (
            EMPTY,
            SellReservations(True, None, {SYMBOL: Decimal(2)}),
            "stale_open_sell_orders",
        ),
    ],
)
def test_unproven_reservation_cases_hold_and_list_issue(plan, recent, older, reason):
    report = _report(plan, recent=recent, older=older)
    [position] = report["positions"]
    assert (position["decision"], position["reason"]) == ("hold", reason)
    assert report["reservation_issues"][0]["reason"] == reason
    assert report["sell_legs"] == []


def test_recovered_ledger_does_not_reenable_plan_built_with_unknown_reservation(plan):
    plan["held"]["quantity"]["reservation_state"] = "unknown"
    report = _report(plan)
    assert report["positions"][0]["reason"] == "plan_sell_reservation_unknown"
    assert report["reservation_issues"][0]["reason"] == "plan_sell_reservation_unknown"
    assert report["sell_legs"] == []


@pytest.mark.parametrize(
    "price_basis", ["average_cost", "break_even", "atr_target_fallback"]
)
def test_weak_basis_defers_with_a_review_date(plan, price_basis):
    plan["held"]["take_profit"]["price_basis"] = price_basis
    report = _report(plan)
    [position] = report["positions"]
    assert position["decision"] == "defer"
    assert position["reason"]
    assert position["next_review_date"] == "2026-12-03"
    assert report["sell_legs"] == []


def test_missing_bars_are_listed_with_named_input(plan):
    plan.update(state="watch", reason_code="insufficient_history", last_bar_at=None)
    report = _report(plan)
    assert report["positions"][0]["decision"] == "defer"
    assert report["deferred_missing_data"] == [
        {
            "account": ACCOUNT,
            "symbol": SYMBOL,
            "missing_input": "completed_daily_bars",
            "next_review_date": "2026-12-03",
        }
    ]


def test_unallocated_reservation_is_printed_once_across_accounts(plan):
    report = _report(
        plan,
        accounts=[_account(), _account("toss:test")],
        recent=SellReservations(True, None, {SYMBOL: Decimal(2)}),
    )
    assert [row["decision"] for row in report["positions"]] == ["hold", "hold"]
    assert all(row["reserved_sell_quantity"] is None for row in report["positions"])
    assert report["reservation_issues"][0]["unallocated_reserved_sell_quantity"] == "2"
    assert report["sell_legs"] == []


def test_exit_requires_explicit_exit_judgement_and_full_quantity(plan):
    plan["held"]["thesis"] = {"state": "broken", "judgement": "exit"}
    assert _report(plan)["positions"][0]["decision"] == "partial_reduce"
    plan["quantity"] = "10"
    assert _report(plan)["positions"][0]["decision"] == "exit"


@pytest.mark.parametrize("output_format", ["json", "markdown"])
def test_cli_formats(plan, monkeypatch, capsys, output_format):
    async def read_report(session_factory, now, markets):
        assert markets == ("kr",)
        return {"as_of": NOW.isoformat(), "markets": [_report(plan)]}

    monkeypatch.setattr(table, "read_report", read_report)
    assert table.main(["--market", "kr", "--format", output_format]) == 0
    output = capsys.readouterr().out
    if output_format == "json":
        assert json.loads(output)["markets"][0]["positions"][0]["symbol"] == SYMBOL
    else:
        assert "### Deferred for missing data" in output
        assert SYMBOL in output
        assert "take_profit" in output and "stop" in output


@pytest.mark.asyncio
async def test_market_inputs_are_read_in_one_read_only_transaction(plan, monkeypatch):
    from contextlib import asynccontextmanager

    calls = []

    class Session:
        active = False

        @asynccontextmanager
        async def begin(self):
            self.active = True
            yield
            self.active = False

        async def execute(self, statement):
            assert self.active
            calls.append(str(statement))

    session = Session()

    @asynccontextmanager
    async def session_factory():
        yield session

    async def holdings(db, market, cutoff):
        assert db.active and cutoff == NOW
        calls.append(("holdings", market))
        return [_account()]

    async def reservations(db, market, cutoff, *, older_open_orders=False):
        assert db.active and cutoff == NOW
        calls.append(("reservations", market, older_open_orders))
        return EMPTY

    async def batch(db, market):
        assert db.active
        calls.append(("batch", market))
        return {"batch_id": 5, "plans": [plan]}

    monkeypatch.setattr(table.readers, "held_accounts", holdings)
    monkeypatch.setattr(table.readers, "sell_reservations", reservations)
    monkeypatch.setattr(table.service, "read_current_v2", batch)
    report = await table.read_report(session_factory, NOW, table.MARKETS)
    assert calls[:2] == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SET LOCAL statement_timeout = '8s'",
    ]
    assert [call for call in calls[2:] if call[0] == "holdings"] == [
        ("holdings", market) for market in ("kr", "us", "upbit")
    ]
    assert [call for call in calls[2:] if call[0] == "reservations"] == [
        ("reservations", market, older)
        for market in ("kr", "us", "upbit")
        for older in (False, True)
    ]
    assert [call for call in calls[2:] if call[0] == "batch"] == [
        ("batch", market) for market in table.MARKETS
    ]
    assert [item["market"] for item in report["markets"]] == list(table.MARKETS)
    assert report["markets"][1]["holdings_market"] == "kr"

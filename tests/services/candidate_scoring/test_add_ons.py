"""Fixture builds exercise the saved run, optional projections and research cohorts."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.schemas.candidate_scoring import AddOnComparison, AddOnEvidence
from app.services.candidate_scoring import forward, inputs
from app.services.candidate_scoring.add_ons import (
    AccountHoldings,
    AddOnInputs,
    compare_accounts,
)
from app.services.candidate_scoring.arm_comparison import decisions_from_run
from app.services.candidate_scoring.build import build_run
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.runs import build_payload, read_run

CUTOFF = datetime(2026, 11, 30, 12, tzinfo=UTC)
ACCOUNT = "kis:kis_live:" + "a" * 64

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("also_discovered", [False, True])
@pytest.mark.parametrize(
    ("market", "currency", "price_age", "holdings_age", "reason"),
    [
        ("us", "USD", 1, 1, None),
        ("us", "USD", 8, 1, "price_stale"),
        ("us", "USD", 1, 8, "holdings_stale"),
        ("kr", "KRW", 1, 1, "at_or_below_no_add_floor"),
    ],
)
async def test_build_stores_account_add_on_evidence(
    monkeypatch, market, currency, price_age, holdings_age, reason, also_discovered
):
    held, new = ("005930", "000660") if market == "kr" else ("AAPL", "MSFT")
    ref = inputs._account_ref(ACCOUNT)
    observed = CUTOFF - timedelta(days=holdings_age)
    snapshot = {
        "account": ACCOUNT,
        "market": market,
        "observed_at": observed,
        "reasons": [],
        "holdings": [
            {
                "symbol": held,
                "currency": currency,
                "quantity": "3",
                "average_cost": "110",
            }
        ],
    }
    stored = {}

    async def execute(statement, params):
        sql = str(statement)
        if "operator_watchlist_history" in sql:
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: []))
        if "candidate_scoring_holdings_publications" in sql:
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(all=lambda: [snapshot])
            )
        if "invest_momentum_event_snapshots" in sql:
            return SimpleNamespace(
                scalars=lambda: [new, held] if also_discovered else [new]
            )
        if "p.side = 'buy'" in sql or "WHERE account IN" in sql:
            return SimpleNamespace(mappings=lambda: [])
        if "FROM public.level_plans" in sql:
            return SimpleNamespace(
                mappings=lambda: [
                    {
                        "symbol": held,
                        "thesis_state": "intact",
                        "stop_price": Decimal(80),
                        "invalidation_price": Decimal(90),
                        "valid_until": CUTOFF + timedelta(hours=1),
                    }
                ]
            )
        if "sector_updated_at" in sql:
            return SimpleNamespace(
                tuples=lambda: SimpleNamespace(all=lambda: [(held, 5)])
            )
        if "INSERT INTO review.candidate_scoring_runs" in sql:
            stored.update(params, stored_at=CUTOFF)
            return None
        if "FROM review.candidate_scoring_runs" in sql:
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(one_or_none=lambda: stored)
            )
        raise AssertionError(sql)

    async def daily_bars(_db, _market, symbols, *_args):
        return {
            symbol: [
                Bar(
                    Decimal(100),
                    Decimal(95),
                    Decimal(500),
                    CUTOFF
                    - timedelta(days=index + (price_age if symbol == held else 1)),
                    CUTOFF
                    - timedelta(days=index + (price_age if symbol == held else 1)),
                    "fixture",
                )
                for index in range(19, -1, -1)
            ]
            for symbol in symbols
        }

    from app.services.candidate_scoring import build, early_store

    monkeypatch.setattr(inputs, "daily_bars", daily_bars)
    monkeypatch.setattr(inputs, "decision_closes", AsyncMock(return_value={}))
    # Use the US-style source bars for KR as well. The fixture's latest bar
    # precedes the KR cutoff's trading day and needs no auction reconstruction.
    monkeypatch.setattr(inputs, "add_provisional_factors", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "add_non_price", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "_asset_exclusions", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "_kr_inputs", AsyncMock(return_value={}))
    monkeypatch.setattr(early_store, "session_bounds", lambda *_: None)
    monkeypatch.setattr(build, "receipt_digests", AsyncMock(return_value={}))
    db = SimpleNamespace(execute=execute)
    policy = load_policy()
    legacy_universe, coverage, sources = await inputs.load_candidates(
        db, market, CUTOFF
    )
    legacy = build_payload(legacy_universe, CUTOFF, market, policy, coverage, sources)
    run_id = await build_run(db, market, CUTOFF, policy, {"kind": "schedule"})
    run = await read_run(db, market, run_id)
    assert [row for row in run["buy"] if row.get("row_kind") != "add_on"] == legacy[
        "buy"
    ]
    comparison = AddOnComparison.model_validate(run["add_on_comparison"])
    outcome = comparison.accounts[ref].add_ons[held]
    assert [row["symbol"] for row in run["sell"]] == [held]

    if reason in ("price_stale", "holdings_stale"):
        assert all(row.get("row_kind") != "add_on" for row in run["buy"])
        assert (outcome.add_on, outcome.reason) == (0, reason)
        return

    add_on = next(row for row in run["buy"] if row.get("row_kind") == "add_on")
    assert add_on["row_kind"] == "add_on"
    evidence = AddOnEvidence.model_validate(add_on["add_on_evidence"])
    assert evidence.thesis_state == "intact"
    assert evidence.downside_pct == "10"
    assert evidence.post_add_concentration[ref].model_dump() == {
        "basis": "marked_holdings_plus_add_notional",
        "holdings_notional": "300",
        "symbol_notional": "300",
        "sector_id": 5,
        "sector_notional": "300",
    }
    assert (outcome.add_on, outcome.reason) == (0, reason or "cash_higher_or_tied")
    if market == "kr":
        assert comparison.no_add_floor_pct == "-8.0"
    else:
        assert comparison.no_add_floor_pct is None

    decisions = decisions_from_run(stored)
    assert {item.group.split(":")[-1] for item in decisions} == {
        "buy",
        "sell",
        "add_on",
    }
    monkeypatch.setattr(forward, "daily_bars", AsyncMock(return_value={}))
    result = await forward.evaluate_run(db, market, run, CUTOFF + timedelta(days=1))
    assert result["horizons"]["1"]["add_on"]["missing_symbols"] == [held]
    assert result["horizons"]["1"]["buy"]["missing_symbols"] == sorted(
        row["symbol"] for row in legacy["buy"] if row["rank"] is not None
    )


async def test_read_old_run_preserves_payload():
    old = {"buy": [{"symbol": "MSFT", "rank": 1, "buy_strength": "3/4"}], "sell": []}
    row = {
        "id": "legacy",
        "market": "us",
        "venue": "US",
        "session": "closed",
        "cutoff_at": CUTOFF,
        "stored_at": CUTOFF,
        "payload": old,
    }
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                mappings=lambda: SimpleNamespace(one_or_none=lambda: row)
            )
        )
    )
    run = await read_run(db, "us")
    assert run["buy"] == old["buy"]
    assert run["sell"] == old["sell"]
    assert "add_on_comparison" not in run


@pytest.mark.parametrize(
    ("add_score", "new_score", "winner", "reason"),
    [
        ("3/4", "1/4", "add_on", None),
        ("3/4", "3/4", "new_buy", "new_buy_higher_or_tied"),
        ("1/4", "1/4", "cash", "cash_higher_or_tied"),
    ],
)
async def test_compare_uses_scores_without_assuming_cash_amount(
    add_score, new_score, winner, reason
):
    rows = sorted(
        [
            {"symbol": "AAPL", "rank": 1, "buy_strength": add_score},
            {"symbol": "MSFT", "rank": 2, "buy_strength": new_score},
        ],
        key=lambda row: row["rank"],
    )
    add_ons = AddOnInputs(
        accounts={
            "account": AccountHoldings(
                CUTOFF - timedelta(hours=1), True, {"AAPL": {"quantity": "1"}}
            )
        },
        evidence={"AAPL": {"close": "100"}},
        discovered_buys={"MSFT"},
    )
    account = compare_accounts(rows, add_ons, CUTOFF, 7)["accounts"]["account"]
    assert account["winner"] == winner
    outcome = account["add_ons"]["AAPL"]
    if reason is None:
        assert "add_on" not in outcome
    else:
        assert (outcome["add_on"], outcome["reason"]) == (0, reason)


@pytest.mark.parametrize(
    ("sector_known", "price_method", "invalidation", "close"),
    [
        pytest.param(True, "limit_at_plan", "93", "100", id="current_writer"),
        pytest.param(False, "limit_at_plan", "93", "100", id="unknown_sector"),
        pytest.param(True, "limit_zone", "94", "93", id="close_below_invalidation"),
        pytest.param(True, "limit_zone", "94", "94", id="close_at_invalidation"),
        pytest.param(True, "limit_zone", "93", "100", id="legacy_writer"),
    ],
)
async def test_sizing_reads_same_account_cash_and_v2_levels(
    sector_known, price_method, invalidation, close
):
    from app.services.candidate_scoring.add_ons import load_add_on_evidence

    ref = inputs._account_ref(ACCOUNT)
    observed = CUTOFF - timedelta(minutes=1)
    symbol = "AAPL"
    other = "toss:toss_live:" + "b" * 64
    holder = {"symbol": symbol, "quantity": "2", "currency": "USD"}

    async def execute(statement, params):
        sql = str(statement)
        if "WHERE account IN" in sql:
            assert params["accounts"] == [ACCOUNT]
            assert other not in params["accounts"]
            assert params["cutoff"] == CUTOFF
            return SimpleNamespace(
                mappings=lambda: [
                    {
                        "account": ACCOUNT,
                        "observed_at": observed,
                        "cash": {"USD": "9800", "KRW": "10000"},
                        "holdings": [
                            {
                                **holder,
                                "mark": "100",
                                "mark_asof": observed.isoformat(),
                                "mark_source": "fixture",
                            }
                        ],
                        "reasons": [],
                        "fx": {
                            "USD/KRW": {
                                "rate": "1000",
                                "source": "fixture",
                                "asof": observed.isoformat(),
                            }
                        },
                    }
                ]
            )
        if "p.side = 'buy'" in sql:
            return SimpleNamespace(
                mappings=lambda: [
                    {
                        "symbol": symbol,
                        "state": "active",
                        "price_method": price_method,
                        "price_upper": "99",
                        "price_lower": "95",
                        "stop_price": "92",
                        "invalidation_price": invalidation,
                        "valid_until": CUTOFF + timedelta(hours=1),
                    }
                ]
            )
        if "p.side = 'reduce'" in sql:
            return SimpleNamespace(
                mappings=lambda: [
                    {
                        "symbol": "MSFT",
                        "stop_price": "90",
                        "thesis_state": "intact",
                        "valid_until": CUTOFF + timedelta(hours=1),
                    }
                ]
            )
        if "sector_updated_at" in sql:
            rows = [(symbol, 5), ("MSFT", 5)] if sector_known else []
            return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: rows))
        raise AssertionError(sql)

    evidence = AddOnInputs(
        accounts={
            ref: AccountHoldings(
                observed,
                True,
                {symbol: holder, "MSFT": {"quantity": "2"}},
                ACCOUNT,
                funding={
                    "orderable_cash": "120",
                    "open_orders": [
                        {
                            "symbol": symbol,
                            "side": "buy",
                            "price": "99",
                            "remaining": "1",
                            "filled": "1",
                        },
                        {
                            "symbol": "MSFT",
                            "side": "buy",
                            "price": "95",
                            "remaining": "1",
                            "filled": "0",
                        },
                        {
                            "symbol": symbol,
                            "side": "sell",
                            "price": "101",
                            "remaining": "1",
                            "filled": "0",
                        },
                    ],
                },
            )
        }
    )
    bar = Bar(Decimal(close), Decimal(95), Decimal(500), observed, observed, "fixture")
    await load_add_on_evidence(
        SimpleNamespace(execute=execute),
        "us",
        CUTOFF,
        {symbol, "MSFT"},
        {
            symbol: [bar],
            "MSFT": [
                Bar(
                    Decimal(100),
                    Decimal(95),
                    Decimal(500),
                    observed,
                    observed,
                    "fixture",
                )
            ],
        },
        evidence,
    )
    comparison = AddOnComparison.model_validate(
        compare_accounts(
            [{"symbol": symbol, "rank": 1, "buy_strength": "3/4"}],
            evidence,
            CUTOFF,
            7,
        )
    )
    outcome = comparison.accounts[ref].add_ons[symbol]
    if Decimal(close) <= Decimal(invalidation):
        assert (outcome.add_on, outcome.reason) == (0, "below_invalidation")
        assert outcome.sizing is None
        return
    assert outcome.reason == (None if sector_known else "sector_cap_unknown")
    sizing = outcome.sizing
    assert sizing is not None
    assert Decimal(sizing.amount) == (99 if sector_known else 0)
    # Gross account valuation had $9,800 USD cash. Only the independently
    # observed $120 can fund this run, even with a $101 open sell.
    assert sizing.orderable_cash == "120"
    assert sizing.reserved_notional == "194"
    assert sizing.limits["account_available_cash"] == "120"
    assert sizing.limits["symbol_remaining_cap"] == "151"
    assert sizing.limits["sector_remaining_cap"] == ("407" if sector_known else None)
    assert Decimal(sizing.estimated_loss_budget) == Decimal("50.05")
    assert Decimal(sizing.reserved_estimated_loss) == Decimal("16.038")
    assert Decimal(sizing.estimated_loss_per_unit) == Decimal("8.019")
    assert sizing.first_price == "99"
    assert sizing.second_condition is not None
    assert sizing.second_condition.price_at_or_below == "95"
    assert sizing.invalidation == "92"

    portfolio = comparison.accounts[ref].portfolio
    assert portfolio is not None
    assert portfolio.symbol_exposure[symbol].model_dump() == {
        "holdings_notional": "200",
        "open_buy_notional": "99",
        "open_sell_notional": "101",
        "total_notional": "299",
    }
    assert portfolio.symbol_exposure["MSFT"].total_notional == "295"
    assert portfolio.open_add_on_estimated_loss == {symbol: "16.038", "MSFT": "5.995"}
    assert Decimal(portfolio.aggregate_estimated_loss) == Decimal(
        "30.052" if sector_known else "22.033"
    )


@pytest.mark.parametrize(
    ("settled", "orderable", "expected"),
    [
        ("120", "220", "120"),  # Buying power includes unsettled sale proceeds.
        ("220", "220", "220"),  # The later cash read confirms the proceeds.
        ("220", "90", "90"),
        ("220", None, None),
        (None, "220", None),
        ("0", "220", "0"),
    ],
)
async def test_orderable_capture_requires_broker_cash_and_settlement(
    settled, orderable, expected, monkeypatch
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.candidate_scoring.funding_capture import kis_funding

    read_orders = AsyncMock(
        return_value=[
            {
                "ord_no": "1",
                "sll_buy_dvsn_cd": "02",
                "pdno": "005930",
                "ord_qty": "3",
                "ccld_qty": "1",
                "ord_unpr": "100",
            }
        ]
    )
    monkeypatch.setattr(DomesticOrderClient, "inquire_korea_orders", read_orders)
    account = SimpleNamespace(
        inquire_domestic_cash_balance=AsyncMock(
            return_value={
                "raw": {"dnca_tot_amt": settled, "stck_cash_ord_psbl_amt": orderable}
            }
        )
    )
    result = await kis_funding(account, object(), "kr")
    read_orders.assert_awaited_once_with(require_complete=True)
    assert result == {
        "orderable_cash": expected,
        "open_orders": [
            {
                "symbol": "005930",
                "side": "buy",
                "price": "100",
                "remaining": "2",
                "filled": "1",
            }
        ],
    }


async def test_scoring_capture_publishes_funding_with_same_account_observation(
    monkeypatch,
):
    from app.services.account_value.snapshot import Observation
    from app.services.candidate_scoring import holdings_capture

    observed = CUTOFF - timedelta(minutes=1)
    evidence = {"orderable_cash": "220", "open_orders": []}
    snapshot = Observation(
        ACCOUNT,
        "kr",
        observed.date(),
        observed,
        (),
        {"KRW": None},
        scoring_funding=evidence,
    )
    reader = AsyncMock(return_value=[snapshot])
    published = AsyncMock()
    monkeypatch.setattr(holdings_capture.BrokerReader, "read", reader)
    monkeypatch.setattr(holdings_capture, "_commit_observation", published)
    await holdings_capture.capture_holdings(object(), "kis", "kr", commit=True)
    assert reader.await_args.kwargs["capture_funding"] is True
    stored = published.await_args.args[1]
    assert stored["account"] == ACCOUNT
    assert stored["cash"] == {"KRW": None, "add_on_funding_v1": evidence}

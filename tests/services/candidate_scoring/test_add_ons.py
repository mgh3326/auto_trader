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
    monkeypatch.setattr(inputs, "read_chart_patterns", AsyncMock(return_value=({}, {})))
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
    observed = CUTOFF - timedelta(hours=1)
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
            return SimpleNamespace(mappings=lambda: [])
        if "sector_updated_at" in sql:
            rows = [(symbol, 5)] if sector_known else []
            return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: rows))
        raise AssertionError(sql)

    evidence = AddOnInputs(
        accounts={ref: AccountHoldings(observed, True, {symbol: holder}, ACCOUNT)}
    )
    bar = Bar(Decimal(close), Decimal(95), Decimal(500), observed, observed, "fixture")
    await load_add_on_evidence(
        SimpleNamespace(execute=execute),
        "us",
        CUTOFF,
        {symbol},
        {symbol: [bar]},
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
    assert (outcome.add_on, outcome.reason) == (0, "reservation_unknown")
    sizing = outcome.sizing
    assert sizing is not None
    assert sizing.amount == "0"
    assert sizing.settled_cash == "9800"
    assert sizing.orderable_cash is None
    assert sizing.estimated_loss_budget == "50.05"
    assert sizing.reserved_notional is None
    assert sizing.limits == {
        "account_available_cash": None,
        "symbol_remaining_cap": "250",
        "sector_remaining_cap": "801" if sector_known else None,
        "estimated_loss_budget": None,
    }
    assert sizing.blockers == [
        "reservation_unknown",
        "cash_unknown",
        *([] if sector_known else ["sector_cap_unknown"]),
    ]
    assert sizing.first_price == "99"
    assert sizing.first_quantity == "0"
    assert sizing.second_condition is not None
    assert sizing.second_condition.price_at_or_below == "95"
    assert sizing.invalidation == invalidation
    portfolio = comparison.accounts[ref].portfolio
    assert portfolio is not None
    assert portfolio.symbol_exposure[symbol].holdings_notional == "200"
    assert portfolio.symbol_exposure[symbol].total_notional is None
    assert portfolio.aggregate_estimated_loss is None

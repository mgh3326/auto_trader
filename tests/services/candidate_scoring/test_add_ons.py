"""Fixture builds exercise the saved run, optional projections and research cohorts."""

import asyncio
from contextlib import asynccontextmanager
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


def _scoring_kis_client(monkeypatch, settings, holdings, market):
    from app.services import invest_home_readers
    from app.services.account_value import readers
    from app.services.brokers.kis.account import AccountClient

    request = AsyncMock()
    client = SimpleNamespace(
        _settings=settings,
        _hdr_base={},
        _ensure_token=AsyncMock(),
        _kis_url=lambda path: path,
        _request_with_rate_limit=request,
        close=AsyncMock(),
    )
    client.account = AccountClient(client)
    client.account.fetch_my_stocks_with_completion = AsyncMock(
        return_value={"rows": holdings, "complete": True}
    )
    monkeypatch.setattr(invest_home_readers, "SafeKISClient", lambda: client)
    monkeypatch.setattr(readers, "kis_live_identity", lambda: ACCOUNT)
    return readers.BrokerReader(None, "kis", market), request, client.account


@pytest.mark.parametrize(
    ("settled", "orderable", "no_credit", "symbol", "expected"),
    [
        ("120", "220", "999", "005930", "120"),
        ("220", "220", "999", "005930", "220"),
        ("220", "90", "999", "005930", "90"),
        ("220", None, "999", "005930", None),
        (None, "220", "999", "005930", None),
        ("0", "220", "999", "005930", "0"),
        pytest.param("300", "250", "90", "005930", "90", id="no-credit-binding"),
        pytest.param("300", "250", None, "005930", None, id="no-credit-missing"),
        pytest.param("300", "250", "999", "0256C0", "250", id="alphanumeric-kr"),
    ],
)
async def test_kis_domestic_funding_reads_cash_only_endpoint_and_partial_order(
    settled,
    orderable,
    no_credit,
    symbol,
    expected,
    monkeypatch,
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient

    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    holding = {"pdno": symbol, "hldg_qty": "3", "prpr": "100"}
    reader, request, _ = _scoring_kis_client(monkeypatch, settings, [holding], "kr")
    request.side_effect = [
        {"rt_cd": "0", "output2": [{"dnca_tot_amt": settled}]},
        {
            "rt_cd": "0",
            "output": {
                "ord_psbl_cash": orderable,
                "nrcvb_buy_amt": no_credit,
                "max_buy_amt": "9999",
            },
        },
    ]
    read_orders = AsyncMock(
        return_value=[
            {
                "odno": "1",
                "ord_gno_brno": "00001",
                "sll_buy_dvsn_cd": "02",
                "pdno": symbol,
                "ord_qty": "3",
                "psbl_qty": "2",
                "tot_ccld_qty": "1",
                "ord_unpr": "100",
            }
        ]
    )
    monkeypatch.setattr(DomesticOrderClient, "inquire_korea_orders", read_orders)

    [observation] = await reader.read(scoring=True, capture_funding=True)
    assert observation.scoring_funding == {
        "orderable_cash": expected,
        "open_orders": [
            {
                "symbol": symbol,
                "side": "buy",
                "price": "100",
                "remaining": "2",
                "filled": "1",
            }
        ],
    }
    assert read_orders.await_count == 2
    _, inquiry = request.await_args_list
    assert inquiry.args == ("GET", "/uapi/domestic-stock/v1/trading/inquire-psbl-order")
    assert inquiry.kwargs["tr_id"] == "TTTC8908R"
    assert inquiry.kwargs["params"] == {
        "CANO": "12345678",
        "ACNT_PRDT_CD": "90",
        "PDNO": symbol,
        "ORD_UNPR": "100",
        "ORD_DVSN": "01",
        "CMA_EVLU_AMT_ICLD_YN": "N",
        "OVRS_ICLD_YN": "N",
    }


@pytest.mark.parametrize(
    "deposit,general,expected",
    [
        ("3080.12", "3080.62", "3080.12"),
        ("4000", "3080.62", "3080.62"),
        pytest.param("1000", None, None, id="missing-general"),
        pytest.param("1000", "invalid", None, id="malformed-general"),
    ],
)
async def test_kis_us_funding_prefers_exact_general_cash_of_us_country(
    monkeypatch,
    deposit,
    general,
    expected,
):
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    reader, request, _ = _scoring_kis_client(monkeypatch, settings, [], "us")
    request.return_value = {
        "rt_cd": "0",
        "output": [
            {
                "crcy_cd": "USD",
                "natn_name": "기타",
                "frcr_dncl_amt1": "100",
                "frcr_ord_psbl_amt1": "100",
            },
            {
                "crcy_cd": "USD",
                "natn_name": "미국",
                "frcr_dncl_amt1": deposit,
                "frcr_ord_psbl_amt1": "0" if expected is not None else "500",
                "frcr_gnrl_ord_psbl_amt": general,
            },
        ],
    }
    monkeypatch.setattr(
        OverseasOrderClient, "inquire_overseas_orders", AsyncMock(return_value=[])
    )
    [observation] = await reader.read(scoring=True, capture_funding=True)
    assert observation.scoring_funding == {
        "orderable_cash": expected,
        "open_orders": [],
    }


@pytest.mark.parametrize("market", ["kr", "us"])
@pytest.mark.parametrize(
    "state",
    ["terminal", "missing_header", "missing_key", "missing_fk", "advancing", "repeat"],
)
async def test_strict_kis_pending_orders_follow_explicit_header(
    monkeypatch, market, state
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    width = "100" if market == "kr" else "200"
    fk, nk = f"ctx_area_fk{width}", f"ctx_area_nk{width}"
    continued = {"rt_cd": "0", "output": [{"pdno": "COMPLETE"}], fk: "F1", nk: "N1"}
    terminal = {**continued, "output": [{"pdno": "LAST"}]}
    pages = {
        "terminal": [(terminal, {"tr_cont": "E"})],
        "missing_header": [(terminal, {})],
        "missing_key": [({**continued, nk: " "}, {"tr_cont": "M"})],
        "missing_fk": [({**continued, fk: " "}, {"tr_cont": "F"})],
        "advancing": [(continued, {"tr_cont": "F"}), (terminal, {"tr_cont": "D"})],
        "repeat": [(continued, {"tr_cont": "F"}), (continued, {"tr_cont": "M"})],
    }[state]
    transport = AsyncMock(side_effect=pages)
    legacy = AsyncMock(return_value={"rt_cd": "0", "output": []})
    parent = SimpleNamespace(
        _settings=SimpleNamespace(kis_account_no="1234567890", kis_access_token="test"),
        _hdr_base={},
        _ensure_token=AsyncMock(),
        _kis_url=lambda path: path,
        _request_with_rate_limit=legacy,
        _request_with_rate_limit_with_headers=transport,
    )
    inquiry = (
        DomesticOrderClient(parent).inquire_korea_orders
        if market == "kr"
        else OverseasOrderClient(parent).inquire_overseas_orders
    )
    if state == "terminal":
        assert await inquiry(require_complete=True) == terminal["output"]
    elif state == "advancing":
        assert (
            await inquiry(require_complete=True)
            == continued["output"] + terminal["output"]
        )
        second = transport.await_args.kwargs
        assert second["headers"]["tr_cont"] == "N"
        assert second["params"][fk.upper()] == "F1"
        assert second["params"][nk.upper()] == "N1"
    else:
        with pytest.raises(RuntimeError, match="KIS pending order"):
            await inquiry(require_complete=True)
    assert transport.await_count == len(pages)
    legacy.assert_not_awaited()


@pytest.mark.parametrize("broker", ["kis", "toss", "upbit"])
@pytest.mark.parametrize(
    "visible", [True, False], ids=["visible-order", "matching-empty-lists"]
)
async def test_funding_is_unknown_if_order_fills_during_holdings_read(
    monkeypatch, broker, visible
):
    from app.services.account_value import readers
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient
    from app.services.brokers.toss import client as toss_client
    from app.services.brokers.toss.dto import TossOrder, TossOrdersPage
    from app.services.brokers.upbit import (
        client as upbit_client,
    )
    from app.services.brokers.upbit import (
        orders as upbit_orders,
    )

    events = []

    def recording(name, *results):
        responses = iter(results)

        async def read(*args, **kwargs):
            events.append(name)
            return next(responses)

        return read

    if broker == "kis":
        import app.services.invest_home_readers as home_readers

        account = SimpleNamespace(
            fetch_my_stocks_with_completion=recording(
                "holdings",
                *(
                    {
                        "rows": [{"ovrs_pdno": "AAPL", "ovrs_cblc_qty": str(qty)}],
                        "complete": True,
                    }
                    for qty in (3, 3 if visible else 5)
                ),
            ),
            inquire_overseas_margin=AsyncMock(
                return_value=[
                    {
                        "crcy_cd": "USD",
                        "natn_name": "US",
                        "frcr_dncl_amt1": "500",
                        "foreign_orderable_cash_exact": "500",
                    }
                ]
            ),
        )
        monkeypatch.setattr(
            home_readers,
            "SafeKISClient",
            lambda: SimpleNamespace(account=account, close=AsyncMock()),
        )
        monkeypatch.setattr(readers, "kis_live_identity", lambda: ACCOUNT)
        raw = [
            {
                "odno": "1",
                "ord_gno_brno": "00001",
                "ord_dt": "20261130",
                "sll_buy_dvsn_cd": "02",
                "pdno": "AAPL",
                "ft_ord_qty": "2",
                "nccs_qty": "2",
                "ft_ccld_qty": "0",
                "ft_ord_unpr3": "100",
            }
        ]
        order_rows = iter([raw if visible else [], []])

        async def read_orders(*args, **kwargs):
            events.append("orders")
            return next(order_rows)

        monkeypatch.setattr(OverseasOrderClient, "inquire_overseas_orders", read_orders)
        market = "us"
    elif broker == "toss":
        market = "us"
        order = TossOrder(
            "1",
            "AAPL",
            "BUY",
            "LIMIT",
            "DAY",
            "OPEN",
            Decimal(100),
            Decimal(2),
            None,
            "USD",
            "2026-11-30T11:00:00Z",
            None,
            {},
        )
        pages = iter(
            [
                TossOrdersPage([order] if visible else [], None, False),
                TossOrdersPage([], None, False),
            ]
        )

        async def list_orders(**kwargs):
            events.append("orders")
            return next(pages)

        client = SimpleNamespace(
            holdings=recording(
                "holdings",
                *(
                    SimpleNamespace(
                        items=[
                            SimpleNamespace(
                                market_country="US", symbol="AAPL", quantity=str(qty)
                            )
                        ]
                    )
                    for qty in (3, 3 if visible else 5)
                ),
            ),
            list_orders=list_orders,
            aclose=AsyncMock(),
        )
        monkeypatch.setattr(toss_client.TossReadClient, "from_settings", lambda: client)
        monkeypatch.setattr(
            readers,
            "toss_live_identity",
            AsyncMock(return_value="toss:toss_live:" + "a" * 64),
        )
    else:
        market = "crypto"
        monkeypatch.setattr(
            readers, "upbit_live_identity", lambda: "upbit:upbit:" + "a" * 64
        )
        monkeypatch.setattr(
            upbit_client,
            "fetch_my_coins",
            recording(
                "holdings",
                *(
                    [
                        {"currency": "KRW", "balance": "1000", "locked": "0"},
                        {"currency": "BTC", "balance": str(qty), "locked": "0"},
                    ]
                    for qty in (3, 3 if visible else 5)
                ),
            ),
        )
        raw = [
            {
                "uuid": "1",
                "market": "KRW-BTC",
                "side": "bid",
                "price": "100",
                "volume": "2",
                "remaining_volume": "2",
                "executed_volume": "0",
            }
        ]
        order_rows = iter([raw if visible else [], []])

        async def fetch_open_orders(*args, **kwargs):
            events.append("orders")
            return next(order_rows)

        monkeypatch.setattr(upbit_orders, "fetch_all_open_orders", fetch_open_orders)
    [observation] = await readers.BrokerReader(None, broker, market).read(
        scoring=True, capture_funding=True
    )
    assert observation.scoring_funding == {"orderable_cash": None, "open_orders": None}
    assert events == ["orders", "holdings", "holdings", "orders"]


@pytest.mark.parametrize("prevented", ["0", "2"], ids=["vanilla", "smp-reduced"])
async def test_held_upbit_coin_and_open_buy_share_market_key(monkeypatch, prevented):
    from app.services.account_value import readers
    from app.services.brokers.upbit import (
        client as upbit_client,
    )
    from app.services.brokers.upbit import (
        orders as upbit_orders,
    )
    from app.services.candidate_scoring.add_ons import load_add_on_evidence

    account = "upbit:upbit:" + "a" * 64
    monkeypatch.setattr(readers, "upbit_live_identity", lambda: account)
    monkeypatch.setattr(
        upbit_client,
        "fetch_my_coins",
        AsyncMock(
            return_value=[
                {"currency": "BTC", "balance": "3", "locked": "0"},
                {"currency": "KRW", "balance": "900", "locked": "100"},
            ]
        ),
    )
    monkeypatch.setattr(
        upbit_orders,
        "fetch_all_open_orders",
        AsyncMock(
            return_value=[
                {
                    "uuid": "1",
                    "market": "KRW-BTC",
                    "side": "bid",
                    "price": "100",
                    "volume": str(1 + int(prevented)),
                    "remaining_volume": "1",
                    "executed_volume": "0",
                    "prevented_volume": prevented,
                },
            ]
        ),
    )
    observed = CUTOFF - timedelta(minutes=1)
    [observation] = await readers.BrokerReader(None, "upbit", "crypto").read(
        scoring=True,
        capture_funding=True,
        observed_at=observed,
    )
    holds = {item.symbol: {"quantity": item.quantity} for item in observation.holdings}
    inputs = AddOnInputs(
        accounts={
            "account": AccountHoldings(
                observed, True, holds, account, observation.scoring_funding
            ),
        }
    )

    async def execute(statement, params):
        if "p.side = 'reduce'" in str(statement):
            return SimpleNamespace(
                mappings=lambda: [
                    {
                        "symbol": "KRW-BTC",
                        "stop_price": "90",
                        "thesis_state": "intact",
                        "valid_until": CUTOFF + timedelta(hours=1),
                    }
                ]
            )
        return SimpleNamespace(mappings=lambda: [])

    await load_add_on_evidence(
        SimpleNamespace(execute=execute),
        "upbit",
        CUTOFF,
        {"KRW-BTC"},
        {
            "KRW-BTC": [
                Bar(
                    Decimal(100),
                    Decimal(95),
                    Decimal(500),
                    observed,
                    observed,
                    "fixture",
                )
            ]
        },
        inputs,
    )
    portfolio = (
        AddOnComparison.model_validate(compare_accounts([], inputs, CUTOFF, 7))
        .accounts["account"]
        .portfolio
    )
    assert portfolio is not None
    assert set(portfolio.symbol_exposure) == {"KRW-BTC"}
    assert portfolio.symbol_exposure["KRW-BTC"].total_notional == "400"
    assert portfolio.open_add_on_estimated_loss == {"KRW-BTC": "11.05"}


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


@pytest.mark.parametrize(
    ("market", "case", "expected"),
    [
        ("kr", "dedupe-copy", 1),
        ("kr", "ambiguous-copy", None),
        ("kr", "different-branch", 2),
        ("kr", "ignore-date", 1),
        ("kr", "branch-changes", None),
        ("kr", "missing-branch", None),
        ("kr", "missing-number", None),
        ("us", "different-branch", 2),
        ("us", "different-date", 2),
        ("us", "missing-date", None),
        ("us", "blank-date", None),
    ],
)
async def test_kis_funding_deduplicates_only_matching_normalized_order_rows(
    monkeypatch,
    market,
    case,
    expected,
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    symbol = "005930" if market == "kr" else "AAPL"
    holdings = (
        [{"pdno": symbol, "hldg_qty": "3", "prpr": "100"}]
        if market == "kr"
        else [{"ovrs_pdno": symbol, "ovrs_cblc_qty": "3"}]
    )
    reader, request, _ = _scoring_kis_client(monkeypatch, settings, holdings, market)
    if market == "kr":
        request.side_effect = [
            {"rt_cd": "0", "output2": [{"dnca_tot_amt": "220"}]},
            {"rt_cd": "0", "output": {"ord_psbl_cash": "220", "nrcvb_buy_amt": "220"}},
        ]
        price_key = "ord_unpr"
        quantities = {"ord_qty": "3", "psbl_qty": "2", "tot_ccld_qty": "1"}
    else:
        request.return_value = {
            "rt_cd": "0",
            "output": [
                {
                    "crcy_cd": "USD",
                    "natn_name": "US",
                    "frcr_dncl_amt1": "220",
                    "frcr_gnrl_ord_psbl_amt": "220",
                }
            ],
        }
        price_key = "ft_ord_unpr3"
        quantities = {"ft_ord_qty": "3", "nccs_qty": "2", "ft_ccld_qty": "1"}
    order = {
        "odno": "1",
        "ord_gno_brno": "00001",
        "sll_buy_dvsn_cd": "02",
        "pdno": symbol,
        price_key: "100",
        "excg_id_dvsn_cd": "KRX",
        **quantities,
    }
    if market == "us":
        order["ord_dt"] = "20261130"
    update = {
        "dedupe-copy": {price_key: "100.0"},
        "ambiguous-copy": {price_key: "101"},
        "different-branch": {"ord_gno_brno": "00002"},
        "ignore-date": {"ord_dt": "20261129"},
        "different-date": {"ord_dt": "20261129"},
        "branch-changes": {"ord_gno_brno": "00002"},
        "missing-branch": {"ord_gno_brno": None},
        "missing-number": {"odno": None, "ord_no": "1"},
        "missing-date": {"ord_dt": None},
        "blank-date": {"ord_dt": " "},
    }[case]
    copy = {**order, "excg_id_dvsn_cd": "NXT", **update}
    if case == "branch-changes":
        listings = [[order], [copy]]
    elif case in {"missing-date", "blank-date"}:
        listings = [[copy], [copy]]
    else:
        listings = [[order, copy], [copy, order]]
    if market == "kr":
        monkeypatch.setattr(
            DomesticOrderClient, "inquire_korea_orders", AsyncMock(side_effect=listings)
        )
    else:
        monkeypatch.setattr(
            OverseasOrderClient,
            "inquire_overseas_orders",
            AsyncMock(side_effect=listings),
        )
    [observation] = await reader.read(scoring=True, capture_funding=True)
    funding = observation.scoring_funding
    assert funding["orderable_cash"] == (None if expected is None else "220")
    if expected is None:
        assert funding["open_orders"] is None
    else:
        assert [
            {**row, "price": Decimal(row["price"])} for row in funding["open_orders"]
        ] == [
            {
                "symbol": symbol,
                "side": "buy",
                "price": Decimal(100),
                "remaining": "2",
                "filled": "1",
            }
        ] * expected


@pytest.mark.parametrize("market", ["kr", "us"])
async def test_toss_routes_alphanumeric_etf_order_by_currency(monkeypatch, market):
    from app.services.account_value import readers
    from app.services.brokers.toss import client as toss_client
    from app.services.brokers.toss.dto import TossOrder, TossOrdersPage

    order = TossOrder(
        "1",
        "0256C0",
        "BUY",
        "LIMIT",
        "DAY",
        "OPEN",
        Decimal(100),
        Decimal(2),
        None,
        "KRW",
        "2026-11-30T11:00:00Z",
        None,
        {},
    )
    latest = SimpleNamespace(
        items=[
            SimpleNamespace(
                market_country="KR",
                symbol="0256C0",
                quantity="3",
                average_purchase_price="90",
            )
        ],
    )
    client = SimpleNamespace(
        holdings=AsyncMock(return_value=latest),
        list_orders=AsyncMock(return_value=TossOrdersPage([order], None, False)),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(toss_client.TossReadClient, "from_settings", lambda: client)
    monkeypatch.setattr(
        readers,
        "toss_live_identity",
        AsyncMock(return_value="toss:toss_live:" + "a" * 64),
    )
    [observation] = await readers.BrokerReader(None, "toss", market).read(
        scoring=True,
        capture_funding=True,
    )
    assert observation.scoring_funding["open_orders"] == (
        [
            {
                "symbol": "0256C0",
                "side": "buy",
                "price": "100",
                "remaining": "2",
                "filled": "0",
            }
        ]
        if market == "kr"
        else []
    )


async def test_non_krw_upbit_order_keeps_combined_eth_exposure_unknown(monkeypatch):
    from app.services.account_value import readers
    from app.services.brokers.upbit import client as upbit_client
    from app.services.brokers.upbit import orders as upbit_orders

    monkeypatch.setattr(
        readers, "upbit_live_identity", lambda: "upbit:upbit:" + "a" * 64
    )
    monkeypatch.setattr(
        upbit_client,
        "fetch_my_coins",
        AsyncMock(
            return_value=[
                {"currency": "ETH", "balance": "3", "locked": "0"},
                {"currency": "KRW", "balance": "900", "locked": "0"},
            ]
        ),
    )
    monkeypatch.setattr(
        upbit_orders,
        "fetch_all_open_orders",
        AsyncMock(
            return_value=[
                {
                    "uuid": "1",
                    "market": "BTC-ETH",
                    "side": "bid",
                    "price": "0.04",
                    "volume": "1",
                    "remaining_volume": "1",
                    "executed_volume": "0",
                },
            ]
        ),
    )
    [observation] = await readers.BrokerReader(None, "upbit", "crypto").read(
        scoring=True, capture_funding=True
    )
    assert [item.symbol for item in observation.holdings] == ["KRW-ETH"]
    assert observation.scoring_funding == {"orderable_cash": None, "open_orders": None}


@pytest.mark.parametrize(
    "halt_at",
    ["deposit", "buy-possible", "usd-margin", "holdings-recheck", "orders-recheck"],
)
async def test_slow_kis_supporting_read_does_not_discard_initial_holdings(
    monkeypatch, halt_at
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient
    from app.services.candidate_scoring import funding_capture

    market = "us" if halt_at == "usd-margin" else "kr"
    holding = (
        {"ovrs_pdno": "AAPL", "ovrs_cblc_qty": "3"}
        if market == "us"
        else {"pdno": "005930", "hldg_qty": "3", "prpr": "100"}
    )
    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    reader, request, account = _scoring_kis_client(
        monkeypatch, settings, [holding], market
    )
    monkeypatch.setattr(funding_capture, "READ_TIMEOUT_SECONDS", 0.01, raising=False)
    cancelled = []

    async def stuck():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(halt_at)

    replies = {
        "inquire_domestic_cash_balance": (
            "deposit",
            {"rt_cd": "0", "output2": [{"dnca_tot_amt": "220"}]},
        ),
        "inquire_domestic_orderable_cash": (
            "buy-possible",
            {"rt_cd": "0", "output": {"ord_psbl_cash": "220", "nrcvb_buy_amt": "220"}},
        ),
        "inquire_overseas_margin": ("usd-margin", None),
    }

    async def cash_reply(*args, api_name, **kwargs):
        phase, value = replies[api_name]
        if phase == halt_at:
            return await stuck()
        return value

    request.side_effect = cash_reply
    primary = account.fetch_my_stocks_with_completion.return_value
    position_reads = iter([primary, primary])
    order_reads = iter([[], []])
    holdings_calls, orders_calls = 0, 0

    async def positions(*args, **kwargs):
        nonlocal holdings_calls
        holdings_calls += 1
        if halt_at == "holdings-recheck" and holdings_calls == 2:
            return await stuck()
        return next(position_reads)

    async def pending(*args, **kwargs):
        nonlocal orders_calls
        orders_calls += 1
        if halt_at == "orders-recheck" and orders_calls == 2:
            return await stuck()
        return next(order_reads)

    account.fetch_my_stocks_with_completion.side_effect = positions
    monkeypatch.setattr(DomesticOrderClient, "inquire_korea_orders", pending)
    monkeypatch.setattr(OverseasOrderClient, "inquire_overseas_orders", pending)
    async with asyncio.timeout(1):
        [observation] = await reader.read(scoring=True, capture_funding=True)
        assert cancelled == [halt_at]
    assert observation.holdings[0].quantity == 3
    assert observation.scoring_funding == {
        "orderable_cash": None,
        "open_orders": None if halt_at.endswith("recheck") else [],
    }


@pytest.mark.parametrize("halt_at", ["holdings-recheck", "deposit", "usd-margin"])
async def test_kis_funding_deadline_stops_repeated_token_expiry(
    monkeypatch,
    halt_at,
):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient
    from app.services.candidate_scoring import funding_capture

    market = "us" if halt_at == "usd-margin" else "kr"
    holding = (
        {"ovrs_pdno": "AAPL", "ovrs_cblc_qty": "3"}
        if market == "us"
        else {"pdno": "005930", "hldg_qty": "3", "prpr": "100"}
    )
    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    reader, request, account = _scoring_kis_client(
        monkeypatch, settings, [holding], market
    )
    parent = account._parent
    parent._token_manager = SimpleNamespace(clear_token=AsyncMock())
    monkeypatch.setattr(funding_capture, "READ_TIMEOUT_SECONDS", 0.03, raising=False)
    expired = {"rt_cd": "1", "msg_cd": "EGW00123"}
    attempts = 0
    cancelled = False

    async def expire():
        nonlocal attempts, cancelled
        attempts += 1
        try:
            await asyncio.sleep(0.001)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return expired

    position_reads = 0

    async def positions(*args, **kwargs):
        nonlocal position_reads
        position_reads += 1
        if position_reads == 1:
            return {"rt_cd": "0", "output1": [holding]}, {"tr_cont": "D"}
        return await expire(), {}

    async def cash(*args, api_name, **kwargs):
        if halt_at != "holdings-recheck":
            return await expire()
        if api_name == "inquire_domestic_cash_balance":
            return {"rt_cd": "0", "output2": [{"dnca_tot_amt": "1000"}]}
        return {
            "rt_cd": "0",
            "output": {"ord_psbl_cash": "1000", "nrcvb_buy_amt": "1000"},
        }

    if halt_at == "holdings-recheck":
        del account.fetch_my_stocks_with_completion
        parent._request_with_rate_limit_with_headers = AsyncMock(side_effect=positions)
    request.side_effect = cash
    monkeypatch.setattr(
        DomesticOrderClient, "inquire_korea_orders", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        OverseasOrderClient, "inquire_overseas_orders", AsyncMock(return_value=[])
    )

    async with asyncio.timeout(1):
        [observation] = await reader.read(scoring=True, capture_funding=True)
    assert observation.holdings[0].quantity == 3
    assert observation.scoring_funding == {
        "orderable_cash": None,
        "open_orders": None if halt_at == "holdings-recheck" else [],
    }
    assert cancelled and attempts > 2


async def test_both_kr_cash_endpoints_share_one_funding_deadline(monkeypatch):
    from app.services.candidate_scoring import funding_capture

    calls = []
    deadline_count = 0

    @asynccontextmanager
    async def timeout(seconds):
        nonlocal deadline_count
        deadline_count += 1
        async with asyncio.timeout(seconds):
            yield

    monkeypatch.setattr(
        funding_capture, "asyncio", SimpleNamespace(timeout=timeout), raising=False
    )

    async def deposit(**kwargs):
        calls.append(("deposit", deadline_count))
        return {"raw": {"dnca_tot_amt": "220"}}

    async def buy_possible(*args):
        calls.append(("buy-possible", deadline_count))
        return Decimal(120)

    account = SimpleNamespace(
        inquire_domestic_cash_balance=deposit,
        inquire_domestic_orderable_cash=buy_possible,
    )
    holdings = [{"pdno": "005930", "hldg_qty": "3", "prpr": "100"}]
    assert await funding_capture.kis_cash(account, "kr", holdings) == Decimal(120)
    assert calls == [("deposit", 1), ("buy-possible", 1)]


async def test_initial_holdings_read_keeps_its_existing_timeout_policy(monkeypatch):
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.candidate_scoring import funding_capture

    settings = SimpleNamespace(kis_account_no="1234567890", kis_access_token="test")
    holdings = [{"pdno": "005930", "hldg_qty": "3", "prpr": "100"}]
    reader, request, account = _scoring_kis_client(
        monkeypatch, settings, holdings, "kr"
    )
    monkeypatch.setattr(funding_capture, "READ_TIMEOUT_SECONDS", 0.01)
    request.side_effect = [
        {"rt_cd": "0", "output2": [{"dnca_tot_amt": "220"}]},
        {"rt_cd": "0", "output": {"ord_psbl_cash": "220", "nrcvb_buy_amt": "220"}},
    ]
    reads = 0

    async def positions(**kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            await asyncio.sleep(0.03)
        return {"rows": holdings, "complete": True}

    account.fetch_my_stocks_with_completion.side_effect = positions
    monkeypatch.setattr(
        DomesticOrderClient, "inquire_korea_orders", AsyncMock(return_value=[])
    )
    [observation] = await reader.read(scoring=True, capture_funding=True)
    assert observation.holdings[0].quantity == 3
    assert observation.scoring_funding == {"orderable_cash": "220", "open_orders": []}

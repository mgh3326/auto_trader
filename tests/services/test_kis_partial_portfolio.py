"""KIS read isolation across home, snapshot, buy plan and report."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.schemas.invest_home import InvestHomeResponse, InvestHomeResponseMeta
from app.services import invest_home_readers as readers
from app.services.action_report.snapshot_backed.collectors.portfolio import (
    PortfolioSnapshotCollector,
)
from app.services.invest_home_service import build_home_summary
from app.services.invest_view_model.buy_plan.service import _cash_accounts
from app.services.investment_snapshots.collectors import CollectorRequest
from app.services.portfolio_snapshot import (
    deserialize_portfolio_snapshot,
    serialize_portfolio_snapshot,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


@pytest.fixture
def kis(monkeypatch):
    account = AsyncMock()
    account.fetch_my_stocks.return_value = [
        {
            "pdno": "005930",
            "prdt_name": "삼성전자",
            "hldg_qty": "1",
            "pchs_amt": "70000",
            "evlu_amt": "72000",
        }
    ]
    account.fetch_my_overseas_stocks.return_value = [
        {
            "ovrs_pdno": "AAPL",
            "ovrs_item_name": "Apple",
            "ovrs_cblc_qty": "1",
            "frcr_pchs_amt1": "100",
            "ovrs_stck_evlu_amt": "110",
        }
    ]
    account.complete = {"KR": True, "US": True}

    async def fetch_with_completion(*, is_overseas, exchange_code="NASD"):
        if is_overseas:
            rows = await account.fetch_my_overseas_stocks(exchange_code=exchange_code)
        else:
            rows = await account.fetch_my_stocks(is_overseas=False)
        return {
            "rows": rows,
            "complete": account.complete["US" if is_overseas else "KR"],
        }

    account.fetch_my_stocks_with_completion.side_effect = fetch_with_completion
    account.inquire_integrated_margin.return_value = {
        "stck_cash_objt_amt": "100000",
        "stck_cash100_max_ord_psbl_amt": "50000",
        "usd_balance": 7,
        "usd_ord_psbl_amt": 5,
    }
    account.inquire_overseas_margin.return_value = []
    monkeypatch.setattr(
        readers, "SafeKISClient", lambda: SimpleNamespace(account=account)
    )
    monkeypatch.setattr(readers, "get_usd_krw_rate", AsyncMock(return_value=1300))
    return account


def _snapshot(result):
    home = InvestHomeResponse(
        homeSummary=build_home_summary(result.accounts),
        accounts=result.accounts,
        holdings=result.holdings,
        groupedHoldings=[],
        meta=InvestHomeResponseMeta(warnings=result.all_warnings),
    )
    return deserialize_portfolio_snapshot(serialize_portfolio_snapshot(home))


@pytest.mark.parametrize(
    ("failure", "markets", "cash", "power", "value", "cost"),
    [
        ("none", ["KR", "US"], (100000, 7), (50000, 5), 215000, 200000),
        ("margin", ["KR", "US"], (None, None), (None, None), 215000, 200000),
        ("kr", ["US"], (None, 7), (None, 5), 143000, 130000),
        ("us", ["KR"], (100000, None), (50000, None), 72000, 70000),
        ("both", [], None, None, None, None),
    ],
)
async def test_read_outcomes(kis, failure, markets, cash, power, value, cost):
    if failure in ("kr", "both"):
        kis.fetch_my_stocks.side_effect = TimeoutError()
    if failure in ("us", "both"):
        kis.fetch_my_overseas_stocks.side_effect = TimeoutError()
    if failure == "margin":
        kis.inquire_integrated_margin.side_effect = TimeoutError()
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    assert [h.market for h in result.holdings] == markets
    assert [call[0] for call in kis.mock_calls][:5] == [
        "fetch_my_stocks_with_completion",
        "fetch_my_stocks",
        "inquire_integrated_margin",
        "fetch_my_stocks_with_completion",
        "fetch_my_overseas_stocks",
    ]
    assert (
        kis.fetch_my_stocks.await_count == kis.fetch_my_overseas_stocks.await_count == 1
    )
    kis.inquire_integrated_margin.assert_awaited_once()
    expected_failed = {"both": {"KR", "US"}, "kr": {"KR"}, "us": {"US"}}
    if failure != "none":
        assert result.failed_markets == expected_failed.get(failure, set())
    if failure == "both":
        assert result.accounts == []
        assert result.warning.holdings_kind == "holdings"
        return
    (account,) = result.accounts
    assert (account.cashBalances.krw, account.cashBalances.usd) == cash
    assert (account.buyingPower.krw, account.buyingPower.usd) == power
    assert (account.valueKrw, account.costBasisKrw, account.pnlKrw) == (
        value,
        cost,
        value - cost,
    )
    if failure == "none":
        assert not result.all_warnings
    elif failure == "margin":
        assert result.warning.holdings_kind == "auxiliary"
    else:
        assert result.warning.holdings_kind == "holdings"
        assert failure.upper() in result.warning.message


@pytest.mark.parametrize(
    "balance,orderable,expected", [(9, 8, (9, 8)), (0, 8, (None, None))]
)
async def test_margin_parse_failure_uses_only_safe_usd(
    kis, monkeypatch, balance, orderable, expected
):
    monkeypatch.setattr(
        readers,
        "extract_domestic_cash_summary_from_integrated_margin",
        MagicMock(side_effect=ValueError()),
    )
    kis.inquire_overseas_margin.return_value = [
        {
            "crcy_cd": "USD",
            "natn_name": "US",
            "frcr_dncl_amt1": balance,
            "frcr_gnrl_ord_psbl_amt": orderable,
        }
    ]
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    (account,) = result.accounts
    assert (account.cashBalances.krw, account.buyingPower.krw) == (None, None)
    assert (account.cashBalances.usd, account.buyingPower.usd) == expected
    assert result.warning.holdings_kind == "auxiliary"


@pytest.mark.parametrize(
    "payload", [{}, {"raw": {}, "usd_balance": 7, "usd_ord_psbl_amt": 5}]
)
async def test_empty_margin_is_not_reported_as_zero(kis, payload):
    kis.inquire_integrated_margin.return_value = payload
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    (account,) = result.accounts
    assert [h.market for h in result.holdings] == ["KR", "US"]
    assert (account.cashBalances.krw, account.buyingPower.krw) == (None, None)
    assert (account.cashBalances.usd, account.buyingPower.usd) == (None, None)
    assert result.warning.holdings_kind == "auxiliary"


async def test_buy_plan_cannot_fall_back_to_kr_cash_after_kr_failure(kis):
    kis.fetch_my_stocks.side_effect = TimeoutError()
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    rows = _cash_accounts(_snapshot(result))
    assert [(row.currency, row.available_cash) for row in rows] == [("USD", 5)]


async def test_snapshot_with_missing_kr(kis, monkeypatch):
    kis.fetch_my_stocks.side_effect = TimeoutError()
    kis.inquire_integrated_margin.side_effect = TimeoutError()
    kis.inquire_overseas_margin.return_value = [
        {
            "crcy_cd": "USD",
            "natn_name": "US",
            "frcr_dncl_amt1": 9,
            "frcr_gnrl_ord_psbl_amt": 8,
        }
    ]
    monkeypatch.setattr(
        readers, "get_usd_krw_rate", AsyncMock(side_effect=TimeoutError())
    )
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    home = _snapshot(result)
    assert [h.symbol for h in home.holdings] == ["AAPL"]
    assert [w.holdings_kind for w in home.meta.warnings] == [
        "holdings",
        "auxiliary",
        "auxiliary",
    ]
    assert [w.message for w in home.meta.warnings] == [
        w.message for w in result.all_warnings
    ]
    assert "환율" in home.meta.warnings[-1].message
    assert home.accounts[0].buyingPower.usd == 8
    assert home.accounts[0].cashBalances.usd == 9


@pytest.mark.parametrize("failure", ["kr", "us", "margin"])
@pytest.mark.parametrize("market", ["kr", "us"])
async def test_market_report(kis, market, failure):
    call = {
        "kr": kis.fetch_my_stocks,
        "us": kis.fetch_my_overseas_stocks,
        "margin": kis.inquire_integrated_margin,
    }[failure]
    call.side_effect = TimeoutError()
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    collector = PortfolioSnapshotCollector(
        session, kis_reader=readers.KISHomeReader(None)
    )
    request = CollectorRequest(
        market=market,
        account_scope="kis_live",
        symbols=None,
        candidate_limit=None,
        policy_snapshot={},
        user_id=42,
    )
    (result,) = await collector.collect(request)
    payload = result.payload_json
    if failure == market:
        assert result.freshness_status == "unavailable"
        assert result.errors_json["reason_code"] == "kis_fetch_failed"
        assert payload["provenance"]["kis_fetch_status"] == "failed"
        assert payload["cash"] is payload["buying_power"] is None
    else:
        assert payload["holdings"][0]["ticker"] == (
            "005930" if market == "kr" else "AAPL"
        )
        if failure == "margin":
            assert result.freshness_status == "partial"
            assert (
                payload["cash"] == payload["buying_power"] == {"krw": None, "usd": None}
            )


async def test_healthy_empty_market_after_other_read_failed(kis):
    kis.fetch_my_stocks.side_effect = TimeoutError()
    kis.fetch_my_overseas_stocks.return_value = []
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    collector = PortfolioSnapshotCollector(
        session, kis_reader=readers.KISHomeReader(None)
    )
    request = CollectorRequest(
        market="us", account_scope="kis_live", policy_snapshot={}, user_id=42
    )
    (result,) = await collector.collect(request)
    assert result.freshness_status == "partial"
    assert result.payload_json["holdings"] == []
    assert result.payload_json["cash"]["usd"] == 7


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("empty", [False, True])
async def test_incomplete_market_discards_rows_and_cash(kis, market, empty):
    kis.complete[market] = False
    if empty:
        call = kis.fetch_my_stocks if market == "KR" else kis.fetch_my_overseas_stocks
        call.return_value = []
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    assert result.failed_markets == {market}
    assert [h.market for h in result.holdings] == ["US" if market == "KR" else "KR"]
    (account,) = result.accounts
    currency = "krw" if market == "KR" else "usd"
    assert getattr(account.cashBalances, currency) is None
    assert getattr(account.buyingPower, currency) is None
    assert result.warning.holdings_kind == "holdings"
    assert market in result.warning.message


async def test_incomplete_kr_and_us_timeout_cannot_publish_kr_report(kis):
    kis.complete["KR"] = False
    kis.fetch_my_overseas_stocks.side_effect = TimeoutError()
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    collector = PortfolioSnapshotCollector(
        session, kis_reader=readers.KISHomeReader(None)
    )
    request = CollectorRequest(
        market="kr", account_scope="kis_live", policy_snapshot={}, user_id=42
    )
    (result,) = await collector.collect(request)
    assert result.freshness_status == "unavailable"
    assert result.errors_json["reason_code"] == "kis_fetch_failed"
    assert result.payload_json["holdings"] == []
    assert result.payload_json["cash"] is result.payload_json["buying_power"] is None


@pytest.mark.parametrize(
    "domestic,expected",
    [
        ({}, (None, None)),
        ({"stck_cash_objt_amt": "100"}, (None, None)),
        ({"stck_cash100_max_ord_psbl_amt": "100"}, (None, None)),
        (
            {"stck_cash_objt_amt": "100", "stck_cash100_max_ord_psbl_amt": "bad"},
            (None, None),
        ),
        (
            {"stck_cash_objt_amt": "bad", "stck_cash100_max_ord_psbl_amt": "100"},
            (None, None),
        ),
        (
            {"stck_cash_objt_amt": "NaN", "stck_cash100_max_ord_psbl_amt": "100"},
            (None, None),
        ),
        (
            {"stck_cash_objt_amt": "100", "stck_cash100_max_ord_psbl_amt": "inf"},
            (None, None),
        ),
        ({"stck_cash_objt_amt": "0", "stck_cash100_max_ord_psbl_amt": "0"}, (0, 0)),
        (
            {"stck_cash_objt_amt": "90", "stck_itgr_cash100_ord_psbl_amt": "80"},
            (90, 80),
        ),
    ],
)
async def test_domestic_cash_needs_raw_evidence(kis, domestic, expected):
    raw = {"usd_balance": "7", "usd_ord_psbl_amt": "5", **domestic}
    kis.inquire_integrated_margin.return_value = readers.AccountClient(
        MagicMock()
    )._parse_margin_response(raw)
    result = await readers.KISHomeReader(None).fetch(user_id=1)
    (account,) = result.accounts
    assert (account.cashBalances.krw, account.buyingPower.krw) == expected
    assert (account.cashBalances.usd, account.buyingPower.usd) == (7, 5)
    assert [h.market for h in result.holdings] == ["KR", "US"]
    kis.inquire_overseas_margin.assert_not_awaited()
    assert [w.holdings_kind for w in result.all_warnings] == (
        ["auxiliary"] if expected[0] is None else []
    )

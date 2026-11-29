"""hk 7369 — ``get_income_history`` hits ``GET /fapi/v1/income`` on demo-fapi.

Read-side signed GET for the USD-M demo income evidence lane. These tests pin
the host/path, the signed query contract (``startTime``/``endTime``/``limit``/
``recvWindow`` + ``timestamp``/``signature``, never the removed ``page``
parameter), and the strict per-row parse — an income row that cannot be keyed
is evidence we must not guess at.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest

from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeResult
from app.services.brokers.binance.futures_demo.execution_client import (
    BinanceFuturesDemoExecutionClient,
)

_FUTURES_DEMO_BASE = "https://demo-fapi.binance.com"
_INCOME_URL = re.compile(r"^https://demo-fapi\.binance\.com/fapi/v1/income\?.*$")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> BinanceFuturesDemoExecutionClient:
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_ENABLED", "true")
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_API_KEY", "DUMMY_FUTURES_DEMO_KEY")
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_API_SECRET", "DUMMY_FUTURES_DEMO_SECRET")
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_BASE_URL", _FUTURES_DEMO_BASE)
    return BinanceFuturesDemoExecutionClient.from_env()


def _row(**overrides):
    row = {
        "symbol": "XRPUSDT",
        "incomeType": "FUNDING_FEE",
        "income": "-0.123456789012345678",
        "asset": "USDT",
        "info": "FUNDING_FEE",
        "time": 1764000000000,
        "tranId": 987654321,
        "tradeId": "",
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_income_hits_demo_fapi_income_path_with_signed_params(
    client: BinanceFuturesDemoExecutionClient, httpx_mock
) -> None:
    httpx_mock.add_response(method="GET", url=_INCOME_URL, status_code=200, json=[])
    await client.get_income_history(
        start_time_ms=1764000000000, end_time_ms=1764100000000
    )

    last = httpx_mock.get_request()
    assert last is not None
    assert last.method == "GET"
    assert last.url.path == "/fapi/v1/income"
    assert last.url.host == "demo-fapi.binance.com"
    query = dict(last.url.params)
    assert query["startTime"] == "1764000000000"
    assert query["endTime"] == "1764100000000"
    assert query["limit"] == "1000"
    assert "recvWindow" in query and "timestamp" in query and "signature" in query
    # Binance removed the page parameter on 2026-10-16 — it must never be sent.
    assert "page" not in query


@pytest.mark.asyncio
async def test_income_parses_rows_with_exact_decimals_and_tran_id_as_text(
    client: BinanceFuturesDemoExecutionClient, httpx_mock
) -> None:
    httpx_mock.add_response(
        method="GET",
        url=_INCOME_URL,
        status_code=200,
        json=[
            _row(),
            _row(
                incomeType="COMMISSION",
                income="-0.0004",
                symbol="",
                tranId="abc-123",
                tradeId=555,
            ),
        ],
    )
    result = await client.get_income_history(start_time_ms=1)

    assert isinstance(result, FuturesDemoIncomeResult)
    first, second = result.entries
    assert first.tran_id == "987654321"
    assert first.income == Decimal("-0.123456789012345678")
    assert first.time_ms == 1764000000000
    assert first.income_type == "FUNDING_FEE"
    assert first.symbol == "XRPUSDT"
    assert first.asset == "USDT"
    assert first.trade_id is None  # provider "" means absent
    assert second.symbol is None  # account-level flow carries "symbol": ""
    assert second.tran_id == "abc-123"
    assert second.trade_id == "555"


@pytest.mark.asyncio
async def test_income_passes_symbol_and_income_type_filters(
    client: BinanceFuturesDemoExecutionClient, httpx_mock
) -> None:
    httpx_mock.add_response(method="GET", url=_INCOME_URL, status_code=200, json=[])
    await client.get_income_history(
        start_time_ms=1, symbol="XRPUSDT", income_type="FUNDING_FEE"
    )
    query = dict(httpx_mock.get_request().url.params)
    assert query["symbol"] == "XRPUSDT"
    assert query["incomeType"] == "FUNDING_FEE"


@pytest.mark.asyncio
async def test_income_omits_end_time_when_not_given(
    client: BinanceFuturesDemoExecutionClient, httpx_mock
) -> None:
    httpx_mock.add_response(method="GET", url=_INCOME_URL, status_code=200, json=[])
    await client.get_income_history(start_time_ms=1)
    query = dict(httpx_mock.get_request().url.params)
    assert "endTime" not in query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"tranId": None},
        {"tranId": ""},
        {"time": None},
        {"incomeType": None},
        {"income": None},
        {"income": 0.5},  # provider sends strings; floats are refused
        {"income": "NaN"},  # Decimal parses these — finite check refuses them
        {"income": "Infinity"},
        {"income": "-inf"},
        {"asset": ""},
        {"symbol": 123},
    ],
)
async def test_income_rejects_unkeyable_rows(
    client: BinanceFuturesDemoExecutionClient, httpx_mock, overrides
) -> None:
    httpx_mock.add_response(
        method="GET", url=_INCOME_URL, status_code=200, json=[_row(**overrides)]
    )
    with pytest.raises(ValueError):
        await client.get_income_history(start_time_ms=1)


@pytest.mark.asyncio
async def test_income_rejects_non_list_body(
    client: BinanceFuturesDemoExecutionClient, httpx_mock
) -> None:
    httpx_mock.add_response(
        method="GET", url=_INCOME_URL, status_code=200, json={"code": -1}
    )
    with pytest.raises(ValueError, match="not a list"):
        await client.get_income_history(start_time_ms=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_time_ms": -1},
        {"start_time_ms": True},
        {"start_time_ms": 1, "limit": 0},
        {"start_time_ms": 1, "limit": 1001},
        {"start_time_ms": 1, "symbol": "  "},
        {"start_time_ms": 1, "income_type": ""},
    ],
)
async def test_income_validates_bounds_before_any_http(
    client: BinanceFuturesDemoExecutionClient, httpx_mock, kwargs
) -> None:
    with pytest.raises(ValueError):
        await client.get_income_history(**kwargs)
    assert httpx_mock.get_requests() == []

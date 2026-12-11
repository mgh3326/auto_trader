from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import httpx
import pandas as pd
import pytest

from app.services.benchmarks import screeners
from app.services.kr_screener.catalog import PRESETS
from app.services.tvscreener_retry import TvScreenerMalformedRequestError

DAY = date(2026, 12, 11)
PRESET = PRESETS["low_per_high_roe"]
QUANTUS_RESPONSE = b"""{
    "country":"KR","page":1,"page_size":50,"total":199,"result_cap":10,
    "locked":true,"universe_size":2443,
    "stocks":[{"ticker":"A005930","country":"Korea","exchange":"KOSPI",
    "per":5.133016062872226,"roe":35.15946175459892,"market_cap":1092669471835199.90}]
}"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_day", "response", "code", "status", "reason"),
    [
        (DAY, QUANTUS_RESPONSE, 200, "partial", None),
        (DAY, b'{"rows":[]}', 200, "failed", "invalid_upstream_schema"),
        (DAY, b"{}", 429, "failed", "rate_limited"),
        (date(2026, 12, 10), b"{}", 200, "session_mismatch", "session_mismatch"),
    ],
)
async def test_quantus_screener(meta_day, response, code, status, reason):
    requests = []

    def fixture(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200, json={"close_dates": {"KR": meta_day.isoformat()}}
            )
        return httpx.Response(code, content=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fixture)) as client:
        run = await screeners.fetch_quantus_screener(
            client, PRESET.id, DAY, screeners.preset_parameters(PRESET)
        )
    assert run.status == status
    assert run.failure_reason == reason
    assert run.session == meta_day
    assert run.evidence["session_basis"] == "quantus_meta_close_date"
    assert len(requests) == (1 if meta_day != DAY else 2)
    if reason is None:
        (row,) = run.rows
        assert (row.symbol, row.rank) == ("005930", 1)
        assert row.values["market_cap"] == {
            "value": "1092669471835199.90",
            "unit": "KRW",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hour", "valid_schema", "expected_session", "status"),
    [
        (7, True, DAY, "partial"),
        (4, True, None, "partial"),
        (7, False, DAY, "failed"),
    ],
)
async def test_tradingview_uses_adapter_and_regular_close(
    monkeypatch, hour, valid_schema, expected_session, status
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 11, hour, tzinfo=UTC)

    frame = pd.DataFrame(
        {
            "symbol": ["KRX:005930"],
            "price_to_earnings_ratio_ttm": [5.125],
            "return_on_equity_ttm": [35.2],
            "market_capitalization": [1092669471835199],
        }
    )
    query = AsyncMock(
        return_value=frame if valid_schema else frame.drop(columns="symbol")
    )
    monkeypatch.setattr(screeners, "datetime", Clock)
    monkeypatch.setattr(screeners.TvScreenerService, "query_stock_screener", query)
    run = await screeners.fetch_tradingview(PRESET, DAY)
    assert run.session == expected_session
    assert run.evidence["session_basis"] == "fetched_after_close"
    assert run.status == status
    assert query.await_args.kwargs["limit"] == 50
    assert len(query.await_args.kwargs["where_clause"].operands) == 5
    if valid_schema:
        (row,) = run.rows
        assert row.symbol == "005930"
        assert row.values["per"] == {"value": "5.125", "unit": "x"}
    else:
        assert run.failure_reason == "invalid_upstream_schema"


@pytest.mark.asyncio
async def test_tradingview_429_is_failed_without_retry(monkeypatch):
    class Adapter:
        def __init__(self, *, max_retries, timeout):
            assert max_retries == 1

        async def query_stock_screener(self, *args, **kwargs):
            try:
                raise RuntimeError("Error: 429: fixture")
            except RuntimeError as exc:
                raise TvScreenerMalformedRequestError("fixture 429") from exc

    monkeypatch.setattr(screeners, "TvScreenerService", Adapter)
    run = await screeners.fetch_tradingview(PRESET, DAY)
    assert (run.status, run.failure_reason, run.rows) == ("failed", "rate_limited", ())


@pytest.mark.asyncio
async def test_tradingview_serializes_strict_per_bounds(
    monkeypatch, allow_tvscreener_http
):
    import json
    from types import SimpleNamespace

    from tvscreener.core import base

    captured = {}

    def post(url, *, data, **kwargs):
        captured.update(json.loads(data))
        return SimpleNamespace(ok=True, json=lambda: {"data": []})

    monkeypatch.setattr(base, "requests", SimpleNamespace(post=post))
    await screeners.fetch_tradingview(PRESET, DAY)
    assert {"left": "price_earnings_ttm", "operation": "greater", "right": 0} in [
        operand["expression"] for operand in captured["filter2"]["operands"]
    ]
    assert {"left": "price_earnings_ttm", "operation": "less", "right": 10} in [
        operand["expression"] for operand in captured["filter2"]["operands"]
    ]

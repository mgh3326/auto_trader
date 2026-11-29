import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.services.brokers.binance.usdm_quote_shadow.collector import (
    CollectorDisabled,
    JsonlRecorder,
    UsdmQuoteCompareCollector,
    build_stream_url,
    require_enabled,
)
from tests.services.brokers.binance.usdm_quote_shadow import fixtures as fx


def test_gate_is_exactly_true() -> None:
    for value in (None, "", "True", "1", "true "):
        with pytest.raises(CollectorDisabled):
            require_enabled(
                {} if value is None else {"BINANCE_USDM_QUOTE_COMPARE_ENABLED": value}
            )
    require_enabled({"BINANCE_USDM_QUOTE_COMPARE_ENABLED": "true"})


def test_stream_urls_separate_fixed_public_and_market_channels() -> None:
    book_url = build_stream_url("bookTicker")
    trade_url = build_stream_url("aggTrade")
    assert book_url.startswith("wss://fstream.binance.com/public/stream?streams=")
    assert trade_url.startswith("wss://fstream.binance.com/market/stream?streams=")
    assert "btcusdt%40bookTicker" in book_url and "xrpusdt%40bookTicker" in book_url
    assert "btcusdt%40aggTrade" in trade_url and "xrpusdt%40aggTrade" in trade_url
    assert (
        "@depth" not in book_url + trade_url and "userData" not in book_url + trade_url
    )


def test_reconnect_gap_is_attached_to_next_comparison(tmp_path: Path) -> None:
    from app.services.brokers.binance.usdm_quote_shadow.collector import (
        UsdmQuoteCompareCollector,
    )

    ticks = iter([1000, 1020, 1021])
    attempts = 0

    class OneFrameSocket:
        request = type(
            "Request",
            (),
            {"headers": {"Host": "fstream.binance.com"}, "path": "/public/stream"},
        )()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            collector.stop.set()
            return fx.BOOK_TICKER

    async def connect(_url: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("fixture disconnect")
        return OneFrameSocket()

    collector = UsdmQuoteCompareCollector(
        JsonlRecorder(tmp_path), connect=connect, clock_ms=lambda: next(ticks)
    )
    asyncio.run(collector.collect_stream("bookTicker"))
    assert collector.stats["reconnects"] == 1
    assert collector._reconnect_gaps["BTCUSDT"] == [20]


def test_comparison_records_exact_spreads_times_and_bp(tmp_path: Path) -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        symbol = request.url.params["symbol"]
        body = dict(fx.REST_BOOK, symbol=symbol)
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(handler)
    rest = httpx.AsyncClient(
        transport=transport, follow_redirects=False, trust_env=False
    )
    clock = iter([1730000010000 + i for i in range(12)])
    collector = UsdmQuoteCompareCollector(
        JsonlRecorder(tmp_path),
        rest_client=rest,
        clock_ms=lambda: next(clock),
    )
    collector.handle_frame(fx.BOOK_TICKER, received_ms=1730000009000)
    rows = asyncio.run(collector.record_comparison(comparison_ms=1730000010000))
    asyncio.run(rest.aclose())
    assert len(rows) == 4
    row = rows[0]
    assert row["ws_bid"] == "67000.01000000"
    assert row["rest_bid"] == "67000.00000000"
    assert row["ws_spread"] == "0.01000000"
    assert row["rest_spread"] == "0.03000000"
    assert row["ws_staleness_ms"] == 1000
    assert row["ws_event_at"] == "2024-10-27T03:33:20.123000+00:00"
    assert row["ws_mid_vs_rest_mid_bp"] == "0"
    assert row["reconnect_gaps_since_previous_row_ms"] == []
    assert len(calls) == 4 and all(
        "/fapi/v1/ticker/bookTicker?symbol=" in x for x in calls
    )
    output = next(tmp_path.glob("*.jsonl")).read_text().splitlines()
    assert len(output) == 4
    assert json.loads(output[0])["ws_bid"] == "67000.01000000"


def test_rest_failure_is_recorded_as_null_and_fail_soft(tmp_path: Path) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    rest = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    collector = UsdmQuoteCompareCollector(JsonlRecorder(tmp_path), rest_client=rest)
    rows = asyncio.run(collector.record_comparison(comparison_ms=1_730_000_010_000))
    asyncio.run(rest.aclose())
    assert len(rows) == 4
    assert rows[0]["rest_bid"] is None
    assert rows[0]["rest_error"] == "HTTPStatusError"
    assert collector.stats["errors"] == 4

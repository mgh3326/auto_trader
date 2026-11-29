import pytest

from app.services.brokers.binance.errors import BinanceLiveHostBlocked
from app.services.brokers.binance.futures_demo.host_allowlist import FUTURES_DEMO_HOSTS
from app.services.brokers.binance.host_allowlist import (
    PUBLIC_FUTURES_STREAM_HOSTS,
    PUBLIC_HOSTS,
)
from app.services.brokers.binance.spot_demo.host_allowlist import SPOT_DEMO_HOSTS
from app.services.brokers.binance.usdm_quote_shadow import collector as collector_module
from app.services.brokers.binance.usdm_quote_shadow.host_allowlist import (
    USDM_PUBLIC_QUOTE_REST_HOSTS,
    USDM_PUBLIC_QUOTE_STREAM_HOSTS,
    assert_quote_rest_url,
    assert_quote_stream_url,
)


def test_new_read_only_host_sets_are_narrow_and_disjoint() -> None:
    assert USDM_PUBLIC_QUOTE_STREAM_HOSTS == frozenset({"fstream.binance.com"})
    assert USDM_PUBLIC_QUOTE_REST_HOSTS == frozenset({"fapi.binance.com"})
    assert USDM_PUBLIC_QUOTE_STREAM_HOSTS == PUBLIC_FUTURES_STREAM_HOSTS
    for allowed in (PUBLIC_HOSTS, SPOT_DEMO_HOSTS, FUTURES_DEMO_HOSTS):
        assert USDM_PUBLIC_QUOTE_STREAM_HOSTS.isdisjoint(allowed)
        assert USDM_PUBLIC_QUOTE_REST_HOSTS.isdisjoint(allowed)
    assert USDM_PUBLIC_QUOTE_STREAM_HOSTS.isdisjoint(USDM_PUBLIC_QUOTE_REST_HOSTS)


def test_exact_documented_urls_are_accepted() -> None:
    assert_quote_stream_url(
        "wss://fstream.binance.com/public/stream?streams=btcusdt%40bookTicker"
    )
    assert_quote_stream_url(
        "wss://fstream.binance.com/market/stream?streams=btcusdt%40aggTrade"
    )
    assert_quote_rest_url(
        "https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=BTCUSDT"
    )


@pytest.mark.parametrize(
    "url",
    [
        "ws://fstream.binance.com/public/stream?streams=btcusdt%40bookTicker",
        "wss://fstream.binance.com.evil.example/public/stream?streams=btcusdt%40bookTicker",
        "wss://fstream.binance.com/stream?streams=btcusdt%40bookTicker",
        "wss://user@fstream.binance.com/public/stream?streams=btcusdt%40bookTicker",
        "wss://fapi.binance.com/public/stream?streams=btcusdt%40bookTicker",
        "wss://fstream.binance.com/market/stream?streams=btcusdt%40bookTicker",
    ],
)
def test_invalid_stream_urls_are_rejected(url: str) -> None:
    with pytest.raises(BinanceLiveHostBlocked):
        assert_quote_stream_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=BTCUSDT",
        "https://fapi.binance.com.evil.example/fapi/v1/ticker/bookTicker?symbol=BTCUSDT",
        "https://fapi.binance.com/fapi/v1/order?symbol=BTCUSDT",
        "https://demo-fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=BTCUSDT",
    ],
)
def test_invalid_rest_urls_are_rejected(url: str) -> None:
    with pytest.raises(BinanceLiveHostBlocked):
        assert_quote_rest_url(url)


def test_connected_socket_redirect_is_closed_and_refused(monkeypatch) -> None:
    class Redirected:
        request = type(
            "Request",
            (),
            {"headers": {"Host": "fstream.binance.com"}, "path": "/market/stream"},
        )()

        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    connected = Redirected()
    seen = {}

    async def fake_connect(url, **kwargs):
        seen.update(url=url, **kwargs)
        return connected

    monkeypatch.setattr(collector_module.websockets, "connect", fake_connect)
    with pytest.raises(BinanceLiveHostBlocked):
        import asyncio

        asyncio.run(
            collector_module.open_market_socket(
                "wss://fstream.binance.com/public/stream?streams=btcusdt%40bookTicker"
            )
        )
    assert connected.closed
    assert seen["proxy"] is None

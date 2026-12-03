import json

import pytest

from app.services.brokers.binance.usdm_quote_shadow.parsing import (
    FrameError,
    parse_frame,
)
from tests.services.brokers.binance.usdm_quote_shadow import fixtures as fx


def test_documented_book_ticker_preserves_decimal_strings() -> None:
    event = parse_frame(fx.BOOK_TICKER)
    assert event.symbol == "BTCUSDT"
    assert event.channel == "bookTicker"
    assert event.event_time_ms == 1730000000123
    assert event.transaction_time_ms == 1730000000122
    assert event.bid == "67000.01000000" and event.ask == "67000.02000000"


def test_documented_agg_trade_preserves_decimal_string() -> None:
    event = parse_frame(fx.AGG_TRADE)
    assert event.channel == "aggTrade"
    assert event.trade_price == "67000.02000000"


@pytest.mark.parametrize(
    "change",
    [
        lambda body: body["data"].__setitem__("s", "BNBUSDT"),
        lambda body: body["data"].__setitem__("E", "1730000000123"),
        lambda body: body["data"].__setitem__("b", "NaN"),
        lambda body: body["data"].__setitem__("a", "0"),
        lambda body: body["data"].__setitem__("e", "depthUpdate"),
    ],
)
def test_malformed_or_out_of_universe_frames_fail_closed(change) -> None:
    body = json.loads(fx.BOOK_TICKER)
    change(body)
    with pytest.raises(FrameError):
        parse_frame(json.dumps(body))


def test_raw_non_combined_frame_is_rejected() -> None:
    with pytest.raises(FrameError):
        parse_frame('{"e":"bookTicker","s":"BTCUSDT","E":1,"b":"1","a":"2"}')

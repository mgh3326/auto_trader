"""The pilot rejects off-grid prices rather than altering the order."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.services.brokers.binance.spot_live_pilot.filters import (
    FilterError,
    validate_filters,
)

INFO = {
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "quoteAsset": "USDT",
            "status": "TRADING",
            "isSpotTradingAllowed": True,
            "orderTypes": ["LIMIT", "MARKET"],
            "filters": [
                {
                    "filterType": "PRICE_FILTER",
                    "minPrice": "0.01",
                    "maxPrice": "1000000",
                    "tickSize": "0.01",
                },
                {
                    "filterType": "LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "100",
                    "stepSize": "0.001",
                },
                {
                    "filterType": "NOTIONAL",
                    "minNotional": "10",
                    "maxNotional": "1000000",
                },
            ],
        }
    ]
}


def test_exact_grid_and_minimum_are_accepted():
    validate_filters(INFO, "BTCUSDT", D("100"), D("0.1"))


@pytest.mark.parametrize(
    ("price", "quantity", "reason"),
    [
        ("100.001", "0.1", "price_off_exchange_grid"),
        ("100", "0.1001", "quantity_off_exchange_grid"),
        ("100", "0.099", "below_exchange_notional"),
        ("100", "2.001", "order_notional_limit"),
    ],
)
def test_price_quantity_and_notional_refusals(price, quantity, reason):
    with pytest.raises(FilterError, match=reason):
        validate_filters(INFO, "BTCUSDT", D(price), D(quantity))


def test_missing_duplicate_and_disabled_filters_fail_closed():
    missing = deepcopy(INFO)
    missing["symbols"][0]["filters"].pop()
    with pytest.raises(FilterError, match="exchange_filter_missing"):
        validate_filters(missing, "BTCUSDT", D("100"), D("0.1"))
    duplicate = deepcopy(INFO)
    duplicate["symbols"][0]["filters"].append(duplicate["symbols"][0]["filters"][0])
    with pytest.raises(FilterError, match="exchange_filter_invalid"):
        validate_filters(duplicate, "BTCUSDT", D("100"), D("0.1"))
    disabled = deepcopy(INFO)
    disabled["symbols"][0]["status"] = "BREAK"
    with pytest.raises(FilterError, match="symbol_not_tradable"):
        validate_filters(disabled, "BTCUSDT", D("100"), D("0.1"))

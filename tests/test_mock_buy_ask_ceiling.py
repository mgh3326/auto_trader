"""hk 8070 — mock-only limit buy may reach the fresh best ask.

A kis_mock limit buy above the last trade is allowed up to the fresh KR best ask,
never above last * (1 + BUY_MARKETABLE_MAX_PREMIUM). Any doubt about the ask
(unavailable, empty, stale, read error, non-KR market) keeps the last-trade
refusal. Live account modes take the unchanged branch and keep the old message.
"""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock

import pytest

from app.core.timezone import now_kst
from app.mcp_server.tooling import order_validation
from app.services.market_data.contracts import OrderbookLevel, OrderbookSnapshot

LAST = 195_700.0
ASK = 195_800.0
BAND_CEILING = LAST * (1.0 + order_validation.BUY_MARKETABLE_MAX_PREMIUM)


def _book(
    *,
    ask: float | None = ASK,
    as_of: dt.datetime | None = None,
    empty: bool = False,
) -> OrderbookSnapshot:
    asks = [] if (ask is None or empty) else [OrderbookLevel(price=ask, quantity=10)]
    return OrderbookSnapshot(
        symbol="005930",
        instrument_type="equity_kr",
        source="kis",
        asks=asks,
        bids=[OrderbookLevel(price=LAST, quantity=10)],
        total_ask_qty=10,
        total_bid_qty=10,
        bid_ask_ratio=1.0,
        as_of=as_of if as_of is not None else now_kst(),
        is_empty_book=empty or ask is None,
    )


async def _preview(price: float, *, is_mock: bool, market_type: str = "equity_kr"):
    return await order_validation._preview_buy(
        symbol="005930",
        order_type="limit",
        quantity=1,
        price=price,
        current_price=LAST,
        market_type=market_type,
        is_mock=is_mock,
    )


@pytest.mark.asyncio
async def test_kis_mock_buy_at_ask_above_last_is_allowed(monkeypatch):
    monkeypatch.setattr(
        order_validation,
        "_fresh_best_ask_for_mock_buy",
        AsyncMock(return_value=ASK),
    )

    result = await _preview(ASK, is_mock=True)

    assert "error" not in result
    assert result["price_reference"] == "ask"
    assert result["ask_price"] == ASK
    assert result["estimated_value"] == pytest.approx(ASK)


@pytest.mark.asyncio
async def test_kis_mock_buy_above_ask_is_refused_naming_ask(monkeypatch):
    monkeypatch.setattr(
        order_validation,
        "_fresh_best_ask_for_mock_buy",
        AsyncMock(return_value=ASK),
    )

    result = await _preview(ASK + 100.0, is_mock=True)

    assert "error" in result
    assert "reference=ask" in result["error"]
    assert str(ASK) in result["error"]


@pytest.mark.asyncio
async def test_kis_mock_buy_ask_unavailable_keeps_last_trade_rule(monkeypatch):
    monkeypatch.setattr(
        order_validation,
        "_fresh_best_ask_for_mock_buy",
        AsyncMock(return_value=None),
    )

    result = await _preview(ASK, is_mock=True)

    assert result["error"] == (
        f"Buy price {ASK} exceeds current price {LAST} "
        "(reference=last; fresh best ask unavailable)"
    )


@pytest.mark.asyncio
async def test_kis_mock_buy_ask_above_band_is_capped_at_last_band(monkeypatch):
    """When the ask itself sits above last * (1 + band), the band binds and the
    refusal names the last-trade reference, not the ask."""
    high_ask = LAST * 1.10
    monkeypatch.setattr(
        order_validation,
        "_fresh_best_ask_for_mock_buy",
        AsyncMock(return_value=high_ask),
    )

    allowed = await _preview(BAND_CEILING, is_mock=True)
    refused = await _preview(BAND_CEILING + 100.0, is_mock=True)

    assert "error" not in allowed
    assert allowed["price_reference"] == "ask"
    assert "error" in refused
    assert "reference=last" in refused["error"]
    assert "marketable band ceiling" in refused["error"]


@pytest.mark.asyncio
async def test_kis_mock_buy_at_or_below_last_never_reads_ask(monkeypatch):
    spy = AsyncMock(return_value=ASK)
    monkeypatch.setattr(order_validation, "_fresh_best_ask_for_mock_buy", spy)

    result = await _preview(LAST, is_mock=True)

    assert "error" not in result
    assert "price_reference" not in result
    spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("market_type", ["equity_us", "crypto"])
async def test_mock_buy_above_last_outside_kr_keeps_last_rule(monkeypatch, market_type):
    spy = AsyncMock(return_value=_book())
    monkeypatch.setattr(order_validation.market_data_service, "get_orderbook", spy)

    result = await _preview(ASK, is_mock=True, market_type=market_type)

    assert "reference=last" in result["error"]
    spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_buy_above_last_is_byte_identical_and_never_reads_ask(monkeypatch):
    """Live account modes (is_mock=False) keep the exact old refusal text and
    never call the ask reader, even when a fresh ask is available."""
    spy = AsyncMock(return_value=ASK)
    monkeypatch.setattr(order_validation, "_fresh_best_ask_for_mock_buy", spy)

    result = await _preview(ASK, is_mock=False)

    assert result == {
        "symbol": "005930",
        "side": "buy",
        "order_type": "limit",
        "current_price": LAST,
        "price": ASK,
        "error": f"Buy price {ASK} exceeds current price {LAST}",
    }
    spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_is_mock_is_live_path(monkeypatch):
    """The default (no is_mock argument) is the live path; the mock branch is off."""
    spy = AsyncMock(return_value=ASK)
    monkeypatch.setattr(order_validation, "_fresh_best_ask_for_mock_buy", spy)

    result = await order_validation._preview_buy(
        symbol="005930",
        order_type="limit",
        quantity=1,
        price=ASK,
        current_price=LAST,
        market_type="equity_kr",
    )

    assert result["error"] == f"Buy price {ASK} exceeds current price {LAST}"
    spy.assert_not_awaited()


# --- helper: _fresh_best_ask_for_mock_buy -----------------------------------


@pytest.mark.asyncio
async def test_helper_returns_fresh_best_ask(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(as_of=now_kst() - dt.timedelta(seconds=1))),
    )

    assert await order_validation._fresh_best_ask_for_mock_buy(
        "005930", "equity_kr"
    ) == pytest.approx(ASK)


@pytest.mark.asyncio
async def test_helper_stale_ask_returns_none(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(as_of=now_kst() - dt.timedelta(seconds=60))),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_future_timestamp_beyond_skew_returns_none(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(as_of=now_kst() + dt.timedelta(seconds=30))),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_missing_timestamp_returns_none(monkeypatch):
    book = _book()
    book.as_of = None
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=book),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_naive_timestamp_returns_none(monkeypatch):
    book = _book()
    book.as_of = dt.datetime.now()
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=book),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_empty_book_returns_none(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(ask=None)),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_read_error_returns_none(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(side_effect=RuntimeError("kis down")),
    )

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("005930", "equity_kr")
        is None
    )


@pytest.mark.asyncio
async def test_helper_non_kr_never_reads_book(monkeypatch):
    spy = AsyncMock(return_value=_book())
    monkeypatch.setattr(order_validation.market_data_service, "get_orderbook", spy)

    assert (
        await order_validation._fresh_best_ask_for_mock_buy("AAPL", "equity_us") is None
    )
    spy.assert_not_awaited()

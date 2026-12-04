"""Limit-buy price validation using the order venue's fresh best ask."""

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
        "_fresh_best_ask_for_buy",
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
        "_fresh_best_ask_for_buy",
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
        "_fresh_best_ask_for_buy",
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
        "_fresh_best_ask_for_buy",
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
    monkeypatch.setattr(order_validation, "_fresh_best_ask_for_buy", spy)

    result = await _preview(LAST, is_mock=True)

    assert "error" not in result
    assert "price_reference" not in result
    spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_mock", [False, True])
async def test_kis_us_keeps_last_rule_without_a_matching_orderbook(
    monkeypatch, is_mock
):
    read = AsyncMock()
    monkeypatch.setattr(order_validation.market_data_service, "get_orderbook", read)

    result = await _preview(ASK, is_mock=is_mock, market_type="equity_us")

    assert "reference=last" in result["error"]
    assert "no proven ask source" in result["error"]
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market_type", "symbol", "is_mock", "is_nxt_eligible", "book_market"),
    [
        ("equity_kr", "005930", True, False, "J"),
        ("equity_kr", "005930", False, False, "J"),
        ("equity_kr", "005930", False, True, "UN"),
        ("crypto", "KRW-BTC", False, False, "crypto"),
    ],
)
async def test_buy_preview_uses_the_right_book_and_falls_back(
    monkeypatch, market_type, symbol, is_mock, is_nxt_eligible, book_market
):
    from app.services.brokers.kis import domestic_orders

    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=is_nxt_eligible)
    )
    now = dt.datetime(2026, 12, 2, 12, 0, tzinfo=now_kst().tzinfo)
    monkeypatch.setattr(order_validation, "now_kst", lambda: now)
    read = AsyncMock()
    if market_type == "equity_kr":
        client = AsyncMock(inquire_orderbook_snapshot=read)
        built: list[dict] = []
        monkeypatch.setattr(
            order_validation,
            "KISClient",
            lambda **kwargs: built.append(kwargs) or client,
        )
    else:
        built = []
        monkeypatch.setattr(order_validation.market_data_service, "get_orderbook", read)

    def set_book(ask=ASK, *, at=now):
        if market_type == "equity_kr":
            read.return_value = (
                {
                    "aspr_acpt_hour": at.strftime("%H%M%S"),
                    "askp1": "" if ask is None else str(ask),
                    "askp_rsqn1": "" if ask is None else "1",
                },
                {},
            )
        else:
            read.return_value = _book(ask=ask, as_of=at)

    set_book()

    async def preview(price, *, side="buy"):
        return await order_validation._preview_order(
            symbol=symbol,
            side=side,
            order_type="limit",
            quantity=1,
            price=price,
            current_price=LAST,
            market_type=market_type,
            is_mock=is_mock,
        )

    assert "error" not in await preview(ASK)
    read.assert_awaited_once_with(symbol, book_market)
    if market_type == "equity_kr":
        # hk 8411: a mock order reads the mock host's book, never the live one.
        assert built and built[0].get("is_mock") is is_mock
    assert "reference=ask" in (await preview(ASK + 1))["error"]

    set_book(BAND_CEILING + 100)
    refusal = (await preview(BAND_CEILING + 1))["error"]
    assert "reference=last" in refusal
    assert "band ceiling" in refusal
    assert "error" not in await preview(BAND_CEILING)

    set_book(at=now - dt.timedelta(seconds=60))
    assert "fresh best ask unavailable" in (await preview(ASK))["error"]

    set_book(None)
    assert "fresh best ask unavailable" in (await preview(ASK))["error"]
    assert "error" not in await preview(LAST)

    # The sell branch bypasses the buy ask reader, including on the live routes.
    read.reset_mock()
    sell = AsyncMock(return_value={"side": "sell"})
    monkeypatch.setattr(order_validation, "_preview_sell", sell)
    assert await preview(ASK, side="sell") == {"side": "sell"}
    sell.assert_awaited_once()
    read.assert_not_awaited()


# --- helper: _fresh_best_ask_for_buy -----------------------------------


@pytest.mark.asyncio
async def test_helper_returns_fresh_best_ask(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(as_of=now_kst() - dt.timedelta(seconds=1))),
    )

    assert await order_validation._fresh_best_ask_for_buy(
        "KRW-BTC", "crypto", is_mock=False
    ) == pytest.approx(ASK)


@pytest.mark.asyncio
async def test_helper_stale_ask_returns_none(monkeypatch):
    monkeypatch.setattr(
        order_validation.market_data_service,
        "get_orderbook",
        AsyncMock(return_value=_book(as_of=now_kst() - dt.timedelta(seconds=60))),
    )

    assert (
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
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
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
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
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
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
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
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
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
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
        await order_validation._fresh_best_ask_for_buy(
            "KRW-BTC", "crypto", is_mock=False
        )
        is None
    )


@pytest.mark.asyncio
async def test_helper_non_kr_never_reads_book(monkeypatch):
    spy = AsyncMock(return_value=_book())
    monkeypatch.setattr(order_validation.market_data_service, "get_orderbook", spy)

    assert (
        await order_validation._fresh_best_ask_for_buy(
            "AAPL", "equity_us", is_mock=False
        )
        is None
    )
    spy.assert_not_awaited()

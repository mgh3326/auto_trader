"""Pins the tvscreener surface that AT reads, for the 0.8.x line (hk 7199).

Runs without network: the library is imported from the installed package and
the scanner request is captured at ``requests.post``. The expected values were
taken from tvscreener 0.3.0 and 0.8.2 with identical output for every AT query
path (KR, US, crypto, the KR/US valuation providers and the capability probe).
"""

from __future__ import annotations

from unittest import mock

import pytest
import tvscreener

from app.mcp_server.tooling.screening import crypto as crypto_screening
from app.mcp_server.tooling.screening import kr as kr_screening
from app.services.tvscreener_service import TvScreenerService

# Enum members that AT names directly (``StockField.X``, ``CryptoField.X``,
# ``Market.X``). Every one must resolve in the installed library.
AT_DIRECT_MEMBERS: dict[str, tuple[str, ...]] = {
    "StockField": (
        "ACTIVE_SYMBOL",
        "AVERAGE_DIRECTIONAL_INDEX_14",
        "CHANGE_PERCENT",
        "COUNTRY",
        "DESCRIPTION",
        "NAME",
        "PRICE",
        "RELATIVE_STRENGTH_INDEX_14",
        "VOLUME",
    ),
    "CryptoField": (
        "AVERAGE_DIRECTIONAL_INDEX_14",
        "CHANGE_PERCENT",
        "EXCHANGE",
        "NAME",
        "PRICE",
        "RELATIVE_STRENGTH_INDEX_14",
        "VALUE_TRADED",
    ),
    "Market": ("AMERICA", "KOREA"),
}

# Alias chains that AT resolves through ``_get_tvscreener_attr``. Each row pins
# the member AT actually gets and the wire field name it sends. The chains that
# are only fallbacks and resolve to nothing are left out on purpose.
AT_ALIAS_CHAINS: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    (
        "StockField",
        ("MARKET_CAPITALIZATION", "MARKET_CAP_BASIC"),
        "MARKET_CAPITALIZATION",
        "market_cap_basic",
    ),
    (
        "StockField",
        ("PRICE_TO_EARNINGS_RATIO_TTM", "PRICE_TO_EARNINGS_TTM"),
        "PRICE_TO_EARNINGS_RATIO_TTM",
        "price_earnings_ttm",
    ),
    (
        "StockField",
        ("PRICE_TO_BOOK_FQ", "PRICE_TO_BOOK_MRQ", "PRICE_BOOK_CURRENT"),
        "PRICE_TO_BOOK_MRQ",
        "price_book_fq",
    ),
    (
        "StockField",
        ("DIVIDENDS_YIELD_CURRENT", "DIVIDENDS_YIELD", "DIVIDENDS_YIELD_FY"),
        "DIVIDENDS_YIELD_CURRENT",
        "dividends_yield_current",
    ),
    (
        "StockField",
        ("DIVIDENDS_YIELD",),
        "DIVIDENDS_YIELD",
        "dividends_yield",
    ),
    ("StockField", ("SECTOR",), "SECTOR", "sector"),
    ("StockField", ("RECOMMENDATION_BUY",), "RECOMMENDATION_BUY", "recommendation_buy"),
    (
        "StockField",
        ("RECOMMENDATION_UNDER",),
        "RECOMMENDATION_UNDER",
        "recommendation_under",
    ),
    ("StockField", ("PRICE_TARGET_1Y",), "PRICE_TARGET_1Y", "price_target_1y"),
    (
        "StockField",
        ("PRICE_TARGET_AVERAGE",),
        "PRICE_TARGET_AVERAGE",
        "price_target_average",
    ),
    (
        "StockField",
        ("PRICE_TARGET_1Y_DELTA",),
        "PRICE_TARGET_1Y_DELTA",
        "price_target_1y_delta",
    ),
    (
        "StockField",
        ("AVERAGE_VOLUME_30_DAY", "AVERAGE_VOLUME_30D", "AVERAGE_VOLUME_30"),
        "AVERAGE_VOLUME_30_DAY",
        "average_volume_30d_calc",
    ),
    ("StockField", ("TYPE",), "TYPE", "type"),
    ("StockField", ("SUBTYPE",), "SUBTYPE", "subtype"),
    ("CryptoField", ("DESCRIPTION",), "DESCRIPTION", "description"),
    ("CryptoField", ("VALUE_TRADED",), "VALUE_TRADED", "Value.Traded"),
    ("CryptoField", ("MARKET_CAP",), "MARKET_CAP", "market_cap"),
    ("CryptoField", ("VOLUME_24H_IN_USD",), "VOLUME_24H_IN_USD", "24h_vol|5"),
)

# Members AT resolves to that tvscreener 0.8.2 flags as deprecated ("TradingView
# returns no data for it"). AT keeps requesting them unchanged, so the request
# is byte-identical to 0.3.0. This pin fails if upstream changes the flag, which
# is the signal to revisit that decision.
# hk 7205: StockField.DIVIDEND_YIELD_FORWARD was removed from the AT alias chains
# (the KR/US dividend fields now resolve to DIVIDENDS_YIELD_CURRENT / DIVIDENDS_YIELD),
# so it is no longer a flagged member that AT resolves to.
KNOWN_DEPRECATED_AT_MEMBERS = {
    ("CryptoField", "MARKET_CAP"),
    ("CryptoField", "VALUE_TRADED"),
}


def _member(enum_name: str, member: str):
    return getattr(tvscreener, enum_name)[member]


@pytest.mark.parametrize(
    ("enum_name", "member"),
    [(e, m) for e, members in AT_DIRECT_MEMBERS.items() for m in members],
)
def test_directly_referenced_enum_members_resolve(enum_name: str, member: str) -> None:
    assert member in getattr(tvscreener, enum_name).__members__


@pytest.mark.parametrize(
    ("enum_name", "candidates", "expected_member", "expected_wire_name"),
    AT_ALIAS_CHAINS,
)
def test_alias_chain_resolves_to_the_member_and_wire_name_at_uses(
    enum_name: str,
    candidates: tuple[str, ...],
    expected_member: str,
    expected_wire_name: str,
) -> None:
    enum = getattr(tvscreener, enum_name)
    resolved = next(name for name in candidates if name in enum.__members__)
    assert resolved == expected_member
    assert enum[resolved].value[1] == expected_wire_name


def test_known_upstream_deprecations_are_pinned() -> None:
    flagged = {
        (enum_name, expected_member)
        for enum_name, candidates, expected_member, _ in AT_ALIAS_CHAINS
        if getattr(_member(enum_name, expected_member), "deprecated", False)
    }
    assert flagged == KNOWN_DEPRECATED_AT_MEMBERS


class _CapturedRequests:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def post(self, url, data=None, **_kwargs):
        import json

        payload = json.loads(data)
        self.payloads.append(payload)
        return _EmptyScanResponse(len(payload["columns"]))


class _EmptyScanResponse:
    status_code = 200
    text = ""
    ok = True

    def __init__(self, column_count: int) -> None:
        self._column_count = column_count

    def json(self) -> dict:
        return {"data": [{"s": "EX:AAA", "d": [None] * self._column_count}]}


@pytest.mark.asyncio
async def test_kr_query_request_and_result_columns_are_unchanged(
    allow_tvscreener_http,
) -> None:
    captured = _CapturedRequests()
    built = kr_screening._build_kr_filters(min_rsi=None, max_rsi=70, min_adx=20)
    assert isinstance(built, dict)

    with mock.patch("requests.post", captured.post):
        frame = await TvScreenerService(timeout=5).query_stock_screener(
            columns=built["columns"],
            where_clause=built["where_conditions"],
            country=None,
            markets=[built["Market"].KOREA],
            limit=None,
        )

    (payload,) = captured.payloads
    assert payload["filter"] == [
        {"left": "RSI", "operation": "eless", "right": 70},
        {"left": "ADX", "operation": "egreater", "right": 20},
    ]
    for wire_name in (
        "market_cap_basic",
        "price_earnings_ttm",
        "price_book_fq",
        "dividends_yield_current",
        "average_volume_30d_calc",
        "RSI[1]",
    ):
        assert wire_name in payload["columns"]
    assert list(frame.columns) == [
        "symbol",
        "name",
        "description",
        "active_symbol",
        "price",
        "relative_strength_index_14",
        "average_directional_index_14",
        "volume",
        "change_percent",
        "market_capitalization",
        "price_to_earnings_ratio_ttm",
        "price_to_book_mrq",
        "dividend_yield_current",
        "sector",
        "recommendation_buy",
        "recommendation_over",
        "recommendation_hold",
        "recommendation_sell",
        "recommendation_under",
        "price_target_1y",
        "price_target_1y_delta",
        "average_volume_30_day",
        "type",
        "subtype",
        "country",
        "update_mode",
        "prev_relative_strength_index_14",
    ]


@pytest.mark.asyncio
async def test_crypto_query_request_is_unchanged(allow_tvscreener_http) -> None:
    captured = _CapturedRequests()
    built = crypto_screening._build_crypto_filters(
        max_rsi=70, sort_by="trade_amount", sort_order="desc", limit=20
    )

    with mock.patch("requests.post", captured.post):
        await TvScreenerService(timeout=5).query_crypto_screener(
            columns=built["columns"],
            where_clause=built["where_conditions"],
            sort_by=built["sort_field"],
            ascending=built["dispatch_sort_order"] == "asc",
            limit=built["query_limit"],
        )

    (payload,) = captured.payloads
    assert payload["filter"] == [
        {"left": "exchange", "operation": "equal", "right": "UPBIT"},
        {"left": "RSI", "operation": "eless", "right": 70},
    ]
    # hk 7205: deprecated VALUE_TRADED / MARKET_CAP are no longer requested; the
    # TradingView sort key is the 24h USD volume (coin market cap is joined later).
    assert payload["sort"] == {"sortBy": "24h_vol|5", "sortOrder": "desc"}
    assert "market_cap" not in payload["columns"]
    assert "Value.Traded" not in payload["columns"]

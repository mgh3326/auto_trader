"""hk 7205 — TradingView fields that return no data are no longer requested.

DB-free: the recorded live probe (fixture), fake tvscreener modules, and pure
helpers. Behavior checked: deprecated fields are not requested; the coin market
cap is null-with-reason, never 0; dividend-gated and market-cap-gated readers
report an all-null partition as a data gap instead of an empty success.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from app.mcp_server.tooling.screening import crypto as screening_crypto
from app.services.invest_kr_fundamentals_snapshots.builder import (
    provider_row_from_mapping,
)
from app.services.invest_view_model import kr_fundamentals_tv_screener as kr_tv
from app.services.invest_view_model import screener_service as screener_svc

FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "tvscreener"
    / "hk7205_live_probe_2026-11-29.json"
)


class _F:
    def __init__(self, label: str) -> None:
        self.label = label


def _fake_crypto_module() -> SimpleNamespace:
    return SimpleNamespace(
        CryptoField=SimpleNamespace(
            NAME=_F("name"),
            DESCRIPTION=_F("description"),
            PRICE=_F("price"),
            CHANGE_PERCENT=_F("change_percent"),
            RELATIVE_STRENGTH_INDEX_14=_F("rsi14"),
            AVERAGE_DIRECTIONAL_INDEX_14=_F("adx14"),
            VOLUME_24H_IN_USD=_F("volume24h"),
            VALUE_TRADED=_F("value_traded"),
            MARKET_CAP=_F("market_cap"),
            EXCHANGE=_F("exchange"),
        ),
        CoinField=SimpleNamespace(
            NAME=_F("name"),
            MARKET_CAP_CALC=_F("market_cap_calc"),
            TOTAL_VALUE_TRADED=_F("total_value_traded"),
        ),
    )


def _requested_labels(fields: list) -> list[str]:
    return [getattr(field, "label", "") for field in fields]


# --- recorded live probe -----------------------------------------------------


def test_recorded_probe_shows_deprecated_fields_empty_and_working_fields_populated() -> (
    None
):
    probe = json.loads(FIXTURE.read_text(encoding="utf-8"))

    kr = probe["kr_stock_screener"]["requested_fields_non_null"]
    assert kr["DIVIDEND_YIELD_FORWARD (dividend_yield_forward, deprecated)"] == 0
    assert kr["DIVIDENDS_YIELD_CURRENT (dividend_yield_current)"] > 0

    pair = probe["crypto_pair_screener"]["requested_fields_non_null"]
    assert pair["MARKET_CAP (market_cap, deprecated)"] == 0
    assert (
        pair["VOLUME_24H_IN_USD (volume_24h_in_usd)"]
        == probe["crypto_pair_screener"]["rows"]
    )

    coin = probe["coin_screener"]
    assert coin["requested_fields_non_null"]["MARKET_CAP (market_cap, deprecated)"] == 0
    assert coin["requested_fields_non_null"]["MARKET_CAP_CALC (market_cap_calc)"] > 0
    assert coin["top_200_by_total_value_traded"]["market_cap_calc_non_null"] == 200


# --- request shape (deprecated fields are not requested) ---------------------


def test_crypto_request_omits_deprecated_fields_and_sorts_by_24h_volume() -> None:
    fake = _fake_crypto_module()
    with patch.object(screening_crypto, "_import_tvscreener", return_value=fake):
        built = screening_crypto._build_crypto_filters(
            max_rsi=None, sort_by="market_cap", sort_order="desc", limit=20
        )

    labels = _requested_labels(built["columns"])
    assert "market_cap" not in labels
    assert "value_traded" not in labels
    assert "volume24h" in labels
    assert built["sort_field"].label == "volume24h"


# --- coin market cap join (null with reason, never 0) ------------------------


def test_coin_base_from_name_strips_one_usd_suffix() -> None:
    assert screening_crypto._coin_base_from_name("BTCUSD") == "BTC"
    assert screening_crypto._coin_base_from_name("USDTUSD") == "USDT"
    assert screening_crypto._coin_base_from_name("USD1WUSD") == "USD1W"
    assert screening_crypto._coin_base_from_name("USD") is None
    assert screening_crypto._coin_base_from_name("XRPKRW") is None


def test_base_from_upbit_market_is_krw_only() -> None:
    assert screening_crypto._base_from_upbit_market("KRW-XRP") == "XRP"
    assert screening_crypto._base_from_upbit_market("BTC-XRP") is None
    assert screening_crypto._base_from_upbit_market("KRW-") is None


def test_coin_market_cap_for_uses_joined_value_when_present() -> None:
    value, reason = screening_crypto._coin_market_cap_for(
        "KRW-BTC", {"BTC": 1.25e12}, None
    )
    assert value == pytest.approx(1.25e12)
    assert reason is None


def test_coin_market_cap_for_absent_base_is_null_with_reason_not_zero() -> None:
    value, reason = screening_crypto._coin_market_cap_for("KRW-ZZZ", {"BTC": 1.0}, None)
    assert value is None
    assert reason == "coin_not_in_tradingview_coin_universe"


def test_coin_market_cap_for_unreadable_screener_is_null_with_reason() -> None:
    value, reason = screening_crypto._coin_market_cap_for("KRW-BTC", None, None)
    assert value is None
    assert reason == "coin_market_cap_unavailable"


@pytest.mark.asyncio
async def test_fetch_coin_market_caps_fails_open_with_reason() -> None:
    class _Broken:
        def __init__(self, timeout=None) -> None:
            pass

        async def query_coin_screener(self, **_kwargs):
            raise RuntimeError("scanner down")

    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _Broken),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert caps is None
    assert reason == "coin_market_cap_unavailable"


# --- readers: all-null partition is a data gap, not an empty success ---------


def test_dividend_gate_over_all_null_partition_reports_data_gap() -> None:
    spec = SimpleNamespace(min_dividend_yield=0.03)
    snaps = [SimpleNamespace(dividend_yield=None), SimpleNamespace(dividend_yield=None)]

    assert kr_tv.dividend_yield_gap_warnings(spec, snaps) == [
        kr_tv.DIVIDEND_YIELD_DATA_GAP_WARNING
    ]


def test_dividend_gate_with_some_values_keeps_per_row_rejection_without_warning() -> (
    None
):
    spec = SimpleNamespace(min_dividend_yield=0.03)
    snaps = [SimpleNamespace(dividend_yield=None), SimpleNamespace(dividend_yield=4.0)]

    assert kr_tv.dividend_yield_gap_warnings(spec, snaps) == []


def test_dividend_gap_is_not_reported_for_presets_without_dividend_gate() -> None:
    spec = SimpleNamespace(min_dividend_yield=None)
    snaps = [SimpleNamespace(dividend_yield=None)]

    assert kr_tv.dividend_yield_gap_warnings(spec, snaps) == []
    assert (
        kr_tv.dividend_yield_gap_warnings(SimpleNamespace(min_dividend_yield=0.03), [])
        == []
    )


def test_crypto_market_cap_gap_reported_when_every_served_row_lacks_it() -> None:
    rows = [{"market_cap": None}, {"market_cap": None}]

    assert screener_svc.crypto_market_cap_gap_warnings(rows) == [
        screener_svc.CRYPTO_MARKET_CAP_DATA_GAP_WARNING
    ]


def test_crypto_market_cap_gap_not_reported_when_any_row_has_value() -> None:
    rows = [{"market_cap": None}, {"market_cap": 1.0e12}]

    assert screener_svc.crypto_market_cap_gap_warnings(rows) == []
    assert screener_svc.crypto_market_cap_gap_warnings([]) == []


# --- KR writer mapping: NaN is missing, never a value -------------------------


def test_kr_provider_mapping_reads_working_column_and_treats_nan_as_missing() -> None:
    base = {
        "symbol": "KRX:005930",
        "name": "005930",
        "description": "삼성전자",
        "price": 356250.0,
        "change_percent": -1.1789,
        "volume": 15118684.0,
        "market_capitalization": 1482709604635.74,
        "price_to_earnings_ratio_ttm": 28.5551,
        "price_to_book_mrq": 4.957,
        "return_on_equity_ttm": 19.1610,
        "dividend_payout_ratio_ttm": 13.2668,
    }

    with_value = provider_row_from_mapping({**base, "dividend_yield_current": 2.5})
    assert with_value is not None
    assert float(with_value.dividend_yield) == pytest.approx(2.5)

    nan_row = provider_row_from_mapping({**base, "dividend_yield_current": math.nan})
    assert nan_row is not None
    assert nan_row.dividend_yield is None


# --- review round 1 (PR #2727): NaN must not block the fallback; 0 must not fall through


_KR_BASE_ROW = {
    "symbol": "KRX:005930",
    "name": "005930",
    "description": "삼성전자",
    "price": 80_000.0,
}


def test_builder_nan_working_column_falls_back_to_next_column() -> None:
    row = provider_row_from_mapping(
        {**_KR_BASE_ROW, "dividend_yield_current": math.nan, "dividend_yield": 2.5}
    )
    assert row is not None
    assert row.dividend_yield is not None
    assert float(row.dividend_yield) == pytest.approx(2.5)


def test_builder_zero_working_column_is_kept_not_replaced() -> None:
    row = provider_row_from_mapping(
        {**_KR_BASE_ROW, "dividend_yield_current": 0.0, "dividend_yield": 2.5}
    )
    assert row is not None
    assert row.dividend_yield is not None
    assert float(row.dividend_yield) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_kr_live_normaliser_nan_working_column_falls_back() -> None:
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling.screening import kr as kr_screening

    universe = [
        {"code": "005930", "short_code": "005930", "name": "삼성전자", "market": "kr"}
    ]
    df = pd.DataFrame(
        [
            {
                "symbol": "KRX:005930",
                "name": "Samsung Electronics",
                "description": "Samsung Electronics",
                "price": 80_000,
                "dividend_yield_current": math.nan,
                "dividend_yield": 2.5,
            }
        ]
    )
    with (
        patch.object(
            kr_screening, "fetch_stock_all_cached", AsyncMock(return_value=universe)
        ),
        patch.object(
            kr_screening, "fetch_valuation_all_cached", AsyncMock(return_value={})
        ),
    ):
        rows = await kr_screening._normalize_kr_results(df, market="kr")

    assert rows
    # 2.5 is a PERCENT from TradingView; the item stores the ratio 0.025.
    assert rows[0]["dividend_yield"] == pytest.approx(0.025)


def test_capability_dividend_alias_resolves_to_the_us_proven_field_first() -> None:
    # DIVIDENDS_YIELD is the column the US valuation provider already reads in
    # production; the capability alias is shared with US and must resolve there.
    from app.services.tvscreener_capabilities import _STOCK_CAPABILITY_ALIASES

    assert _STOCK_CAPABILITY_ALIASES["dividend_yield"][0] == "DIVIDENDS_YIELD"


class _EmptyCoinService:
    def __init__(self, timeout=None) -> None:
        pass

    async def query_coin_screener(self, **_kwargs):
        return pd.DataFrame()


class _UnnamedCoinService:
    def __init__(self, timeout=None) -> None:
        pass

    async def query_coin_screener(self, **_kwargs):
        return pd.DataFrame({"market_cap_calc": [1.0]})


@pytest.mark.asyncio
async def test_empty_coin_screener_is_unavailable_not_absent() -> None:
    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _EmptyCoinService),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert caps is None
    assert reason == "coin_market_cap_unavailable"


@pytest.mark.asyncio
async def test_coin_screener_without_name_column_is_unavailable() -> None:
    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _UnnamedCoinService),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert caps is None
    assert reason == "coin_market_cap_unavailable"


# --- review round 2 (PR #2727): percent -> ratio, and USD -> KRW for coin caps


@pytest.mark.asyncio
async def test_kr_live_dividend_percent_gates_against_ratio_threshold() -> None:
    """0.48 is a percent (0.48%); min_dividend_yield=3 (a percent) must exclude it.

    The live filter compares against the ratio threshold (3 -> 0.03), so the item
    has to hold a ratio. Before the fix the item held 0.48 and passed the gate.
    """
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling.screening import kr as kr_screening
    from app.mcp_server.tooling.screening.common import (
        _apply_basic_filters,
        _normalize_dividend_yield_threshold,
    )

    universe = [
        {"code": "005930", "short_code": "005930", "name": "삼성전자", "market": "kr"}
    ]
    df = pd.DataFrame(
        [
            {
                "symbol": "KRX:005930",
                "name": "Samsung Electronics",
                "description": "Samsung Electronics",
                "price": 80_000,
                "dividend_yield_current": 0.48,
            }
        ]
    )
    with (
        patch.object(
            kr_screening, "fetch_stock_all_cached", AsyncMock(return_value=universe)
        ),
        patch.object(
            kr_screening, "fetch_valuation_all_cached", AsyncMock(return_value={})
        ),
    ):
        rows = await kr_screening._normalize_kr_results(df, market="kr")

    assert rows[0]["dividend_yield"] == pytest.approx(0.0048)
    _, threshold = _normalize_dividend_yield_threshold(3)
    assert _apply_basic_filters(rows, None, None, None, threshold, None) == []


@pytest.mark.asyncio
async def test_coin_market_caps_are_converted_from_usd_to_krw() -> None:
    """CoinScreener caps are USD; the crypto market_cap field is KRW (CoinGecko).

    Before the fix the USD value was returned unchanged, mixing currencies.
    """
    usd_caps = pd.DataFrame({"name": ["BTCUSD"], "market_cap_calc": [1_000_000_000.0]})

    class _UsdCoinService:
        def __init__(self, timeout=None) -> None:
            pass

        async def query_coin_screener(self, **_kwargs):
            return usd_caps

    async def _rate():
        return SimpleNamespace(default_rate=1300.0)

    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _UsdCoinService),
        patch.object(screening_crypto, "get_usd_krw_rate_details", _rate),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert reason is None
    assert caps is not None
    assert caps["BTC"] == pytest.approx(1_300_000_000_000.0)


@pytest.mark.asyncio
async def test_coin_market_caps_unavailable_without_a_usd_krw_rate() -> None:
    """No live rate means no KRW cap; a USD number is never returned as market_cap."""
    usd_caps = pd.DataFrame({"name": ["BTCUSD"], "market_cap_calc": [1_000_000_000.0]})

    class _UsdCoinService:
        def __init__(self, timeout=None) -> None:
            pass

        async def query_coin_screener(self, **_kwargs):
            return usd_caps

    async def _no_rate():
        raise RuntimeError("fx down")

    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _UsdCoinService),
        patch.object(screening_crypto, "get_usd_krw_rate_details", _no_rate),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert caps is None
    assert reason == "coin_market_cap_fx_unavailable"


@pytest.mark.asyncio
async def test_coin_frame_with_no_usable_cap_is_unavailable_not_absent() -> None:
    """A frame of names with null/NaN/zero caps is an unanswered field, not absence.

    Before the fix this returned ({}, None), which every row then reported as
    "coin not in the coin universe" (a false absence reason).
    """
    no_values = pd.DataFrame(
        {
            "name": ["BTCUSD", "ETHUSD", "XRPUSD"],
            "market_cap_calc": [None, float("nan"), 0.0],
        }
    )

    class _NoValueCoinService:
        def __init__(self, timeout=None) -> None:
            pass

        async def query_coin_screener(self, **_kwargs):
            return no_values

    with (
        patch.object(
            screening_crypto, "_import_tvscreener", return_value=_fake_crypto_module()
        ),
        patch.object(screening_crypto, "TvScreenerService", _NoValueCoinService),
    ):
        caps, reason = await screening_crypto._fetch_coin_market_caps()

    assert caps is None
    assert reason == "coin_market_cap_unavailable"

"""
Shared scaffolding utilities for MCP tooling tests.

This module provides reusable test utilities for testing MCP server tools.
Import from this module rather than duplicating code across test files.

Usage:
    from tests._mcp_tooling_support import (
        DummyMCP,
        DummySessionManager,
        build_tools,
        _patch_runtime_attr,
    )
"""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from app.mcp_server.profiles import McpProfile
from app.mcp_server.tooling import (
    analysis_analyze,
    analysis_rankings,
    analysis_recommend,
    analysis_screen_core,
    analysis_screening,
    analysis_tool_handlers,
    fundamentals_handlers,
    fundamentals_sources_binance,
    fundamentals_sources_coingecko,
    fundamentals_sources_common,
    fundamentals_sources_finnhub,
    fundamentals_sources_indices,
    fundamentals_sources_naver,
    fundamentals_sources_yfinance,
    market_data_indicators,
    market_data_quotes,
    order_execution,
    order_journal,
    order_validation,
    orders_history,
    orders_modify_cancel,
    portfolio_allocation,
    portfolio_cash,
    portfolio_holdings,
    trade_journal_tools,
)
from app.mcp_server.tooling.fundamentals import _crypto as fundamentals_crypto
from app.mcp_server.tooling.fundamentals import _financials as fundamentals_financials
from app.mcp_server.tooling.fundamentals import (
    _market_index as fundamentals_market_index,
)
from app.mcp_server.tooling.fundamentals import _news as fundamentals_news
from app.mcp_server.tooling.fundamentals import _profiles as fundamentals_profiles
from app.mcp_server.tooling.fundamentals import (
    _support_resistance as fundamentals_support_resistance,
)
from app.mcp_server.tooling.fundamentals import _valuation as fundamentals_valuation
from app.mcp_server.tooling.registry import register_all_tools
from app.mcp_server.tooling.screening import crypto as screening_crypto
from app.mcp_server.tooling.screening import kr as screening_kr
from app.mcp_server.tooling.screening import us as screening_us
from app.services.upbit_market_event import (
    STATE_NONE,
    STATE_STALE,
    STATE_UNKNOWN,
    STATE_WARNING,
    MarketEventState,
)


class DummyMCP:
    """
    Mock MCP server that captures tool registrations for testing.

    Use with build_tools() to get a dict of all registered tools.
    """

    def __init__(self) -> None:
        self.tools: dict[str, Callable[..., Any]] = {}

    def tool(self, name: str, description: str, **_options: Any):
        """Decorator that captures tool registrations."""
        del description

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.tools[name] = func
            return func

        return decorator

    def list_tools(self):
        """Mirror FastMCP.list_tools() — objects exposing a ``.name``."""
        return [SimpleNamespace(name=name) for name in self.tools]


class DummySessionManager:
    """Async context manager wrapper for an AsyncSession-like object."""

    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, exc_type, exc, tb):
        return None


class _TvCondition:
    def __init__(self, label: str) -> None:
        self.label = label

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        return isinstance(other, _TvCondition) and self.label == other.label

    def __and__(self, other: object) -> object:
        raise AssertionError("crypto filters must not be combined with '&'")


class _TvField:
    def __init__(self, label: str) -> None:
        self.label = label

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        return cast(bool, cast(object, _TvCondition(f"{self.label}=={other}")))

    def isin(self, other: object) -> _TvCondition:
        values = list(cast(Any, other))
        return _TvCondition(f"{self.label} in {values}")


class _ScalarResult:
    """Helper class for mocking database scalar query results."""

    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _DummyRouteDB:
    """
    Dummy database for route testing that returns pre-configured results.

    Each call to execute() returns the next value from execute_results.
    """

    def __init__(self, execute_results: list[object | None]):
        self._execute_results = list(execute_results)
        self.calls = 0

    async def execute(self, query):
        del query
        if self.calls < len(self._execute_results):
            value = self._execute_results[self.calls]
        else:
            value = None
        self.calls += 1
        return _ScalarResult(value)


# Modules that expose runtime attributes that may need patching
_PATCH_MODULES = (
    analysis_analyze,
    analysis_rankings,
    analysis_recommend,
    analysis_screen_core,
    analysis_screening,
    analysis_tool_handlers,
    fundamentals_handlers,
    fundamentals_crypto,
    fundamentals_financials,
    fundamentals_market_index,
    fundamentals_news,
    fundamentals_profiles,
    fundamentals_support_resistance,
    fundamentals_valuation,
    fundamentals_sources_binance,
    fundamentals_sources_coingecko,
    fundamentals_sources_common,
    fundamentals_sources_finnhub,
    fundamentals_sources_indices,
    fundamentals_sources_naver,
    fundamentals_sources_yfinance,
    market_data_indicators,
    market_data_quotes,
    order_execution,
    order_journal,
    order_validation,
    orders_history,
    orders_modify_cancel,
    portfolio_allocation,
    portfolio_cash,
    portfolio_holdings,
    trade_journal_tools,
    screening_kr,
    screening_us,
    screening_crypto,
)


def build_tools(
    profile: McpProfile = McpProfile.DEFAULT,
) -> dict[str, Callable[..., Any]]:
    """
    Build and return a dict of all registered MCP tools.

    Returns:
        Dictionary mapping tool names to their handler functions.
    """
    mcp = DummyMCP()
    register_all_tools(cast(Any, mcp), profile=profile)
    return mcp.tools


@pytest.fixture
def fake_crypto_tvscreener_module() -> SimpleNamespace:
    return SimpleNamespace(
        CryptoField=SimpleNamespace(
            NAME=_TvField("name"),
            DESCRIPTION=_TvField("description"),
            PRICE=_TvField("price"),
            CHANGE_PERCENT=_TvField("change_percent"),
            RELATIVE_STRENGTH_INDEX_14=_TvField("rsi14"),
            AVERAGE_DIRECTIONAL_INDEX_14=_TvField("adx14"),
            VOLUME_24H_IN_USD=_TvField("volume24h"),
            VALUE_TRADED=_TvField("value_traded"),
            MARKET_CAP=_TvField("market_cap"),
            EXCHANGE=_TvField("exchange"),
        ),
        # hk 7205: coin-level market cap comes from CoinScreener (MARKET_CAP_CALC).
        CoinField=SimpleNamespace(
            NAME=_TvField("name"),
            MARKET_CAP_CALC=_TvField("market_cap_calc"),
            TOTAL_VALUE_TRADED=_TvField("total_value_traded"),
        ),
    )


@pytest.fixture
def mock_krx_stocks() -> list[dict[str, Any]]:
    return [
        {
            "code": "005930",
            "name": "삼성전자",
            "close": 80000.0,
            "change_rate": 2.5,
            "change_price": 2000,
            "market": "KOSPI",
            "market_cap": 4800000,
        },
        {
            "code": "000660",
            "name": "SK하이닉스",
            "close": 150000.0,
            "change_rate": -1.2,
            "change_price": -1800,
            "market": "KOSPI",
            "market_cap": 150000,
        },
    ]


@pytest.fixture
def mock_krx_etfs() -> list[dict[str, Any]]:
    return [
        {
            "code": "069500",
            "name": "KODEX 200",
            "close": 45000.0,
            "market": "KOSPI",
            "market_cap": 45000,
            "index_name": "KOSPI 200",
        },
        {
            "code": "114800",
            "name": "KODEX 반도체",
            "close": 12000.0,
            "market": "KOSPI",
            "market_cap": 1200,
            "index_name": "Wise 반도체지수",
        },
    ]


@pytest.fixture
def mock_valuation_data() -> dict[str, dict[str, Any]]:
    return {
        "005930": {"per": 12.5, "pbr": 1.2, "dividend_yield": 0.0256},
        "000660": {"per": None, "pbr": None, "dividend_yield": None},
        "035420": {"per": 0, "pbr": 0.8, "dividend_yield": 0.035},
    }


@pytest.fixture
def mock_yfinance_screen() -> Callable[..., dict[str, Any]]:
    def mock_screen_func(query, size, sortField, sortAsc, session=None):
        assert session is not None
        return {
            "quotes": [
                {
                    "symbol": "AAPL",
                    "shortname": "Apple Inc.",
                    "lastprice": 175.5,
                    "percentchange": 1.2,
                    "dayvolume": 50000000,
                    "intradaymarketcap": 2800000000000,
                    "peratio": 28.5,
                    "forward_dividend_yield": 0.005,
                },
                {
                    "symbol": "MSFT",
                    "shortname": "Microsoft Corp",
                    "lastprice": 330.0,
                    "percentchange": -0.5,
                    "dayvolume": 20000000,
                    "intradaymarketcap": 2500000000000,
                    "peratio": 32.0,
                    "forward_dividend_yield": 0.008,
                },
                {
                    "symbol": "GOOGL",
                    "shortname": "Alphabet Inc.",
                    "lastprice": 140.0,
                    "percentchange": 0.8,
                    "dayvolume": 15000000,
                    "intradaymarketcap": 1500000000000,
                    "peratio": 22.0,
                    "forward_dividend_yield": 0.0,
                },
            ]
        }

    return mock_screen_func


@pytest.fixture
def mock_upbit_coins() -> list[dict[str, Any]]:
    return [
        {
            "market": "KRW-BTC",
            "korean_name": "비트코인",
            "trade_price": 100_000_000,
            "signed_change_rate": 0.01,
            "acc_trade_price_24h": 1_000_000_000_000,
        },
        {
            "market": "KRW-ETH",
            "korean_name": "이더리움",
            "trade_price": 5_000_000,
            "signed_change_rate": 0.02,
            "acc_trade_price_24h": 800_000_000_000,
        },
    ]


_ALERT_STATE_UNSET = object()


def market_event_state(
    state: str,
    *,
    caution_types: tuple[str, ...] = (),
    market: str = "",
) -> MarketEventState:
    """Build a ``MarketEventState`` for screener tests (hk 6026)."""
    if state == STATE_WARNING:
        warning: bool | None = True
    elif state in {STATE_UNKNOWN, STATE_STALE}:
        warning = None
    else:
        warning = False
    return MarketEventState(
        market=market,
        state=state,
        warning=warning,
        caution_types=tuple(caution_types),
        observed_at=None,
        reason="test",
    )


class DeclaredMarketEventStates(dict):
    """``get_upbit_market_event_states`` double for screener tests.

    The screener treats a market that is *missing* from the real state map as
    ``unknown`` (fail closed). A fixture whose intent is "no alerts" must not
    enumerate every symbol the screener may emit, so this mapping answers
    ``none`` for undeclared keys. Tests that need an ``unknown``/``stale``/
    ``warning``/``caution`` market declare it explicitly.
    """

    def get(self, key, default=None):
        found = dict.get(self, key, _ALERT_STATE_UNSET)
        if found is _ALERT_STATE_UNSET:
            return market_event_state(STATE_NONE)
        return found


def market_event_states_mock(
    states: dict[str, MarketEventState] | None = None,
):
    """Async double for the screener's single market-alert state lookup."""
    declared = DeclaredMarketEventStates(states or {})

    async def _mock(db=None, *, quote_currency=None, fiat=None, now=None):
        _ = (quote_currency, fiat, db, now)
        return declared

    return _mock


@pytest.fixture
def _mock_crypto_external_sources(monkeypatch: pytest.MonkeyPatch):
    async def mock_market_cap_cache_get():
        return {
            "data": {},
            "cached": True,
            "age_seconds": 0.0,
            "stale": False,
            "error": None,
        }

    async def mock_fetch_ohlcv_for_indicators(
        symbol: str, market_type: str, count: int
    ):
        del symbol, market_type, count
        return pd.DataFrame()

    monkeypatch.setattr(
        screening_crypto,
        "get_upbit_market_event_states",
        market_event_states_mock(),
    )
    monkeypatch.setattr(
        screening_crypto._CRYPTO_MARKET_CAP_CACHE,
        "get",
        mock_market_cap_cache_get,
    )


@pytest.fixture
def _mock_kr_screen_external_sources(monkeypatch: pytest.MonkeyPatch):
    """Default-fake the three live network boundaries of KR screening.

    ROB-1144: the KRX/Naver/Finnhub calls below are reached by *every* KR
    ``screen_stocks`` invocation, and both production call sites swallow the
    exception (``except Exception: pass`` in ``screening.kr._screen_kr`` and
    ``_normalize_kr_results``; ``asyncio.gather(return_exceptions=True)`` in
    ``_fetch_screen_enrichment_payload``). So an un-faked test does not fail —
    it just silently performs real DNS + HTTP against data.krx.co.kr,
    api.finnhub.io and finance.naver.com, which is what made
    ``test_kr_etf_has_asset_type_and_category`` a ~30s flake.

    Deliberately faked at the *leaf providers*, not at the orchestrators:

    * ``fetch_valuation_all_cached`` is patched on ``screening.kr`` (the binding
      both call sites use), so a test that verifies valuation merge or
      valuation-failure handling overrides it with its own mock and keeps
      exercising the real merge code. Fixtures run before the test body, so a
      per-test ``monkeypatch.setattr`` always wins over this default.
    * ``_fetch_screen_enrichment_kr`` is **not** patched. Faking that
      orchestrator would delete the coverage of its partial-failure and
      both-providers-failed warning paths. Instead its two leaf providers are
      patched, so those tests override the same two leaves and still run the
      real orchestrator.

    Only ``sector`` and ``consensus`` are read out of the two provider payloads
    (see ``_fetch_screen_enrichment_payload``), so empty dicts are a faithful
    stand-in for "provider returned nothing" and change no assertion.
    """

    async def mock_fetch_valuation_all_cached(
        market: str = "ALL", **kwargs: Any
    ) -> dict[str, dict[str, Any]]:
        del market, kwargs
        return {}

    async def mock_fetch_company_profile_finnhub(symbol: str) -> dict[str, Any]:
        del symbol
        return {}

    async def mock_fetch_investment_opinions_naver(
        symbol: str, limit: int, window_months: int = 12
    ) -> dict[str, Any]:
        del symbol, limit, window_months
        return {}

    monkeypatch.setattr(
        screening_kr, "fetch_valuation_all_cached", mock_fetch_valuation_all_cached
    )
    monkeypatch.setattr(
        fundamentals_sources_naver,
        "_fetch_company_profile_finnhub",
        mock_fetch_company_profile_finnhub,
    )
    monkeypatch.setattr(
        fundamentals_sources_naver,
        "_fetch_investment_opinions_naver",
        mock_fetch_investment_opinions_naver,
    )


def _patch_runtime_attr(
    monkeypatch: pytest.MonkeyPatch, attr_name: str, value: object
) -> None:
    """
    Patch a runtime attribute across all modules that expose it.

    Args:
        monkeypatch: pytest monkeypatch fixture
        attr_name: Name of the attribute to patch
        value: New value for the attribute

    Raises:
        AttributeError: If no module exposes the specified attribute
    """
    matched = False
    for module in _PATCH_MODULES:
        if hasattr(module, attr_name):
            monkeypatch.setattr(module, attr_name, value)
            matched = True
    if not matched:
        raise AttributeError(f"No runtime module exposes attribute '{attr_name}'")


def _upbit_name_lookup_mock(name_map: dict[str, str]) -> AsyncMock:
    """
    Create a mock for Upbit symbol name lookup.

    Args:
        name_map: Dictionary mapping currency symbols to display names

    Returns:
        AsyncMock that implements the lookup function
    """

    async def _lookup(currency: str, quote_currency: str = "KRW", db=None) -> str:
        _ = quote_currency, db
        key = str(currency).upper()
        return name_map.get(key, key)

    return AsyncMock(side_effect=_lookup)


def _patch_httpx_async_client(
    monkeypatch: pytest.MonkeyPatch, async_client_class: type
) -> None:
    """
    Patch httpx.AsyncClient across all modules that use it.

    Args:
        monkeypatch: pytest monkeypatch fixture
        async_client_class: Mock class to replace AsyncClient
    """
    for module in (
        analysis_tool_handlers,
        fundamentals_sources_binance,
        fundamentals_sources_coingecko,
        fundamentals_sources_indices,
        fundamentals_sources_naver,
    ):
        monkeypatch.setattr(module.httpx, "AsyncClient", async_client_class)


def _patch_yf_ticker(
    monkeypatch: pytest.MonkeyPatch,
    ticker_factory: Callable[[str], object],
) -> None:
    """
    Patch yfinance.Ticker across modules that use it.

    Args:
        monkeypatch: pytest monkeypatch fixture
        ticker_factory: Factory function that creates Ticker mock objects
    """

    def wrapped_ticker(symbol, session=None):
        assert session is not None
        return ticker_factory(symbol)

    monkeypatch.setattr(fundamentals_sources_yfinance.yf, "Ticker", wrapped_ticker)
    monkeypatch.setattr(fundamentals_sources_indices.yf, "Ticker", wrapped_ticker)


def _single_row_df() -> pd.DataFrame:
    """
    Create a single-row DataFrame with standard OHLCV columns.

    Useful for mocking price/volume data in tests.

    Returns:
        DataFrame with one row of sample data
    """
    return pd.DataFrame(
        [
            {
                "date": "2024-01-01",
                "time": "09:30:00",
                "open": 100.0,
                "high": 110.0,
                "low": 90.0,
                "close": 105.0,
                "volume": 1000,
                "value": 105000.0,
            }
        ]
    )


# Sync hint for KR symbol universe
_KR_SYNC_HINT = "uv run python scripts/sync_kr_symbol_universe.py"

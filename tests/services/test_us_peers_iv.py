"""US peers and option IV provider adapter (hk 7203). No network, no database.

Fixtures are shaped after the tvscreener 0.8.2 documented return frames:
- get_peers: scanner.py docstring (symbol, name, description, industry, sector,
  market_cap, close, change, currency)
- search_symbols: scanner.py docstring (symbol, ticker, description, type,
  exchange, currency, country, isin, cusip, typespecs, is_primary_listing)
- get_iv_term_structure: volatility.py docstring (kind, tenor, span_value,
  span_unit, days, iv)
- get_volatility_smile: volatility.py docstring (strike, iv)
- OptionScreener: core/option.py (Expiration column, ascending by expiration)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

import pandas as pd
import pytest
import requests
from tvscreener.field.option import OptionField

from app.services import us_peers_iv
from app.services.domain_errors import CallerInputError
from app.services.us_peers_iv import (
    UsPeersIvError,
    _decimal_text,
    fetch_us_option_iv,
    fetch_us_peers,
    normalize_us_ticker,
)

pytestmark = pytest.mark.unit


class _Resp:
    """Minimal stand-in for requests.Response (only status_code is read)."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


SEARCH_COLUMNS = [
    "symbol",
    "ticker",
    "description",
    "type",
    "exchange",
    "currency",
    "country",
    "isin",
    "cusip",
    "typespecs",
    "is_primary_listing",
]
PEER_COLUMNS = [
    "symbol",
    "name",
    "description",
    "industry",
    "sector",
    "market_cap",
    "close",
    "change",
    "currency",
]
TERM_COLUMNS = ["kind", "tenor", "span_value", "span_unit", "days", "iv"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any real HTTP call from these tests is a failure, not a silent fetch."""

    def _blocked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network call attempted from a unit test")

    monkeypatch.setattr(requests.sessions.Session, "request", _blocked)


def _search_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    base = {
        "isin": None,
        "cusip": None,
        "typespecs": [],
        "is_primary_listing": True,
        "country": "US",
        "currency": "USD",
    }
    return pd.DataFrame([{**base, **row} for row in rows], columns=SEARCH_COLUMNS)


AAPL_SEARCH = _search_frame(
    [
        {
            "symbol": "BATS:AAPL",
            "ticker": "AAPL",
            "description": "Apple Inc.",
            "type": "stock",
            "exchange": "BATS",
            "is_primary_listing": False,
        },
        {
            "symbol": "NASDAQ:AAPL",
            "ticker": "AAPL",
            "description": "Apple Inc.",
            "type": "stock",
            "exchange": "NASDAQ",
        },
        {
            "symbol": "NASDAQ:AAPLX",
            "ticker": "AAPLX",
            "description": "Other",
            "type": "stock",
            "exchange": "NASDAQ",
        },
    ]
)

MSFT_PEERS = pd.DataFrame(
    [
        {
            "symbol": "NASDAQ:MSFT",
            "name": "MSFT",
            "description": "Microsoft Corporation",
            "industry": "Systems Software",
            "sector": "Technology Services",
            "market_cap": 3.1e12,
            "close": 420.5,
            "change": 0.8,
            "currency": "USD",
        },
        {
            "symbol": "NASDAQ:ORCL",
            "name": "ORCL",
            "description": "Oracle Corporation",
            "industry": "Systems Software",
            "sector": "Technology Services",
            "market_cap": 5.5e11,
            "close": 180.0,
            "change": -0.4,
            "currency": "USD",
        },
    ],
    columns=PEER_COLUMNS,
)

TERM_FRAME = pd.DataFrame(
    [
        {
            "kind": "listed",
            "tenor": "7d",
            "span_value": 7,
            "span_unit": "d",
            "days": 7.0,
            "iv": 0.27,
        },
        {
            "kind": "standard",
            "tenor": "1m",
            "span_value": 1,
            "span_unit": "m",
            "days": 365 / 12,
            "iv": 0.265,
        },
        {
            "kind": "standard",
            "tenor": "3m",
            "span_value": 3,
            "span_unit": "m",
            "days": 3 * 365 / 12,
            "iv": float("nan"),
        },
    ],
    columns=TERM_COLUMNS,
)

SMILE_FRAME = pd.DataFrame(
    {"strike": [140.0, 150.0, 160.0], "iv": [0.31, 0.29, 0.3]},
    columns=["strike", "iv"],
)


def _expiry_frame(*dates: str) -> pd.DataFrame:
    label = OptionField.EXPIRATION.label
    return pd.DataFrame({label: pd.to_datetime(list(dates))})


class _FakeOptionScreener:
    calls: list[tuple[str, Any]] = []
    frame: pd.DataFrame = pd.DataFrame()

    def __init__(self, underlying: str) -> None:
        self.underlying = underlying
        _FakeOptionScreener.calls.append(("init", underlying))

    def where(self, condition: Any) -> _FakeOptionScreener:
        _FakeOptionScreener.calls.append(("where", condition))
        return self

    def set_range(self, start: int, end: int) -> _FakeOptionScreener:
        _FakeOptionScreener.calls.append(("range", (start, end)))
        return self

    def get(self) -> pd.DataFrame:
        return _FakeOptionScreener.frame


@pytest.fixture
def screener(monkeypatch: pytest.MonkeyPatch) -> type[_FakeOptionScreener]:
    _FakeOptionScreener.calls = []
    _FakeOptionScreener.frame = _expiry_frame("2026-12-18", "2027-01-15")
    monkeypatch.setattr(us_peers_iv, "_option_screener", _FakeOptionScreener)
    return _FakeOptionScreener


# ---------------------------------------------------------------------------
# Refusals before the network
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("aapl", "AAPL"),
        ("  spy ", "SPY"),
        ("BRK-B", "BRK.B"),
        ("BRK/B", "BRK.B"),
        ("BRK.B", "BRK.B"),
    ],
)
def test_normalize_accepts_us_tickers_in_db_form(raw: str, expected: str) -> None:
    assert normalize_us_ticker(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["005930", "KRW-BTC", "^GSPC", "NASDAQ:AAPL", "EURUSD=X", "", "   ", 123, None],
)
def test_normalize_refuses_non_us_shapes_before_network(raw: object) -> None:
    with pytest.raises(UsPeersIvError) as info:
        normalize_us_ticker(raw)
    assert info.value.error_code == "unsupported_symbol"


def test_refused_symbol_never_reaches_the_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        us_peers_iv, "search_symbols", lambda *a, **k: calls.append("search")
    )
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("KRW-BTC"))
    assert info.value.error_code == "unsupported_symbol"
    assert calls == []


@pytest.mark.parametrize("limit", [0, 51, -1, True, "10", 2.0])
def test_limit_is_checked_as_a_caller_argument(limit: Any) -> None:
    with pytest.raises(CallerInputError):
        asyncio.run(fetch_us_peers("AAPL", limit))


# ---------------------------------------------------------------------------
# Peers
# ---------------------------------------------------------------------------


def test_peers_success_maps_rows_to_db_form_with_exact_market_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    seen: dict[str, Any] = {}

    def _peers(symbol: str, n: int, by: str) -> pd.DataFrame:
        seen.update(symbol=symbol, n=n, by=by)
        return MSFT_PEERS

    monkeypatch.setattr(us_peers_iv, "get_peers", _peers)

    result = asyncio.run(fetch_us_peers("aapl", 5))

    assert seen == {"symbol": "NASDAQ:AAPL", "n": 5, "by": "industry"}
    assert result["success"] is True
    assert result["symbol"] == "AAPL"
    assert result["count"] == 2
    assert result["source"] == "tradingview_tvscreener"
    assert result["basis"].startswith("same industry by size")
    assert "supply-chain" in result["basis"]
    assert result["peers"][0] == {
        "symbol": "MSFT",
        "name": "Microsoft Corporation",
        "market_cap": "3100000000000",
        "industry": "Systems Software",
        "sector": "Technology Services",
    }
    assert result["peers"][1]["symbol"] == "ORCL"
    assert result["fetched_at"].endswith("+00:00")


def test_peers_resolution_skips_non_primary_and_other_tickers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only_decoys = _search_frame(
        [
            {
                "symbol": "BATS:AAPL",
                "ticker": "AAPL",
                "description": "x",
                "type": "stock",
                "exchange": "BATS",
                "is_primary_listing": False,
            },
            {
                "symbol": "NASDAQ:AAPLX",
                "ticker": "AAPLX",
                "description": "x",
                "type": "stock",
                "exchange": "NASDAQ",
            },
        ]
    )
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: only_decoys)
    monkeypatch.setattr(
        us_peers_iv,
        "get_peers",
        lambda *a, **k: pytest.fail("get_peers must not run without a primary listing"),
    )
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "unsupported_symbol"


def test_peers_unknown_or_no_industry_maps_to_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _no_industry(*a: Any, **k: Any) -> pd.DataFrame:
        raise ValueError("NASDAQ:AAPL is unknown or has no industry")

    monkeypatch.setattr(us_peers_iv, "get_peers", _no_industry)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "unsupported_symbol"


def test_peers_empty_frame_is_no_data_not_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(
        us_peers_iv,
        "get_peers",
        lambda *a, **k: pd.DataFrame(columns=PEER_COLUMNS),
    )
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "no_data"


@pytest.mark.parametrize(
    "exc",
    [
        requests.ConnectionError("down"),
        requests.Timeout("slow"),
        requests.HTTPError("boom", response=_Resp(500)),
    ],
)
def test_peers_transport_and_5xx_map_to_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _fail(*a: Any, **k: Any) -> pd.DataFrame:
        raise exc

    monkeypatch.setattr(us_peers_iv, "get_peers", _fail)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "provider_unavailable"
    assert info.value.error_class == type(exc).__name__


def test_peers_request_json_error_is_not_reported_as_unknown_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # requests' JSON decode error is also a ValueError; it must stay a provider failure.
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _bad_json(*a: Any, **k: Any) -> pd.DataFrame:
        raise requests.exceptions.JSONDecodeError("bad", "{", 0)

    monkeypatch.setattr(us_peers_iv, "get_peers", _bad_json)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "provider_unavailable"


def test_search_failure_is_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _down(*a: Any, **k: Any) -> pd.DataFrame:
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(us_peers_iv, "search_symbols", _down)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "provider_unavailable"


# ---------------------------------------------------------------------------
# Option IV
# ---------------------------------------------------------------------------


def test_iv_success_returns_term_structure_and_nearest_smile(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", lambda s: TERM_FRAME)
    seen: dict[str, Any] = {}

    def _smile(symbol: str, expiration: Any, x: str) -> pd.DataFrame:
        seen.update(symbol=symbol, expiration=expiration, x=x)
        return SMILE_FRAME

    monkeypatch.setattr(us_peers_iv, "get_volatility_smile", _smile)

    result = asyncio.run(fetch_us_option_iv("AAPL"))

    assert result["success"] is True
    assert result["symbol"] == "AAPL"
    assert result["term_structure"][0] == {
        "kind": "listed",
        "tenor": "7d",
        "days": "7",
        "iv": "0.27",
    }
    assert result["term_structure"][1]["iv"] == "0.265"
    assert result["dropped_nonfinite_points"] == 1  # the NaN 3m point
    assert len(result["term_structure"]) == 2
    assert result["smile"]["expiration"] == "2026-12-18"
    assert result["smile"]["x"] == "strike"
    assert result["smile"]["points"][1] == {"strike": "150", "iv": "0.29"}
    assert seen["symbol"] == "NASDAQ:AAPL"
    assert seen["x"] == "strike"
    assert seen["expiration"].isoformat() == "2026-12-18"
    assert result["source"] == "tradingview_tvscreener"
    assert result["fetched_at"].endswith("+00:00")


def test_iv_caveat_names_the_missing_option_scanner_fields(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", lambda s: TERM_FRAME)
    monkeypatch.setattr(
        us_peers_iv, "get_volatility_smile", lambda *a, **k: SMILE_FRAME
    )
    result = asyncio.run(fetch_us_option_iv("AAPL"))
    assert (
        "options_scanner_has_no_last_price_volume_or_open_interest" in result["caveats"]
    )
    assert (
        "implied_volatility_is_a_decimal_fraction_0.27_means_27_percent"
        in (result["caveats"])
    )


def test_iv_nearest_expiry_is_on_or_after_today_and_sorted(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    # The screener is asked for expirations on or after the New York date and is
    # limited to a small chain page; the earliest returned expiry is used.
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", lambda s: TERM_FRAME)
    chosen: dict[str, Any] = {}

    def _smile(symbol: str, expiration: Any, x: str) -> pd.DataFrame:
        chosen["expiration"] = expiration
        return SMILE_FRAME

    monkeypatch.setattr(us_peers_iv, "get_volatility_smile", _smile)
    asyncio.run(fetch_us_option_iv("AAPL"))
    ops = [op for op, _ in screener.calls]
    assert ops == ["init", "where", "range"]
    assert screener.calls[0] == ("init", "NASDAQ:AAPL")
    condition = screener.calls[1][1]
    assert condition is not None
    assert chosen["expiration"].isoformat() == "2026-12-18"


def test_iv_empty_term_structure_is_no_data(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(
        us_peers_iv,
        "get_iv_term_structure",
        lambda s: pd.DataFrame(columns=TERM_COLUMNS),
    )
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_option_iv("AAPL"))
    assert info.value.error_code == "no_data"


def test_iv_term_404_is_no_data_and_500_is_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _not_found(s: str) -> pd.DataFrame:
        raise requests.HTTPError("404", response=_Resp(404))

    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", _not_found)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_option_iv("AAPL"))
    assert info.value.error_code == "no_data"

    def _server_error(s: str) -> pd.DataFrame:
        raise requests.HTTPError("500", response=_Resp(500))

    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", _server_error)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_option_iv("AAPL"))
    assert info.value.error_code == "provider_unavailable"


def test_iv_no_listed_expiry_is_no_data(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", lambda s: TERM_FRAME)
    screener.frame = pd.DataFrame()
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_option_iv("AAPL"))
    assert info.value.error_code == "no_data"


def test_iv_smile_without_points_is_no_data(
    monkeypatch: pytest.MonkeyPatch, screener: type[_FakeOptionScreener]
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    monkeypatch.setattr(us_peers_iv, "get_iv_term_structure", lambda s: TERM_FRAME)
    monkeypatch.setattr(
        us_peers_iv,
        "get_volatility_smile",
        lambda *a, **k: pd.DataFrame(
            {"strike": [], "iv": []}, columns=["strike", "iv"]
        ),
    )
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_option_iv("AAPL"))
    assert info.value.error_code == "no_data"


def test_slow_provider_is_bounded_by_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _slow(*a: Any, **k: Any) -> pd.DataFrame:
        time.sleep(0.5)
        return MSFT_PEERS

    monkeypatch.setattr(us_peers_iv, "get_peers", _slow)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL", timeout_s=0.05))
    assert info.value.error_code == "provider_unavailable"
    assert info.value.error_class == "TimeoutError"


def test_other_value_error_from_the_provider_is_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the documented unknown/no-industry ValueError is a caller refusal;
    # any other ValueError from tvscreener is a provider or parse fault.
    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)

    def _shape(*a: Any, **k: Any) -> pd.DataFrame:
        raise ValueError("unexpected response shape")

    monkeypatch.setattr(us_peers_iv, "get_peers", _shape)
    with pytest.raises(UsPeersIvError) as info:
        asyncio.run(fetch_us_peers("AAPL"))
    assert info.value.error_code == "provider_unavailable"
    assert info.value.error_class == "ValueError"


def test_timed_out_calls_cannot_exhaust_the_shared_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setattr(us_peers_iv, "search_symbols", lambda *a, **k: AAPL_SEARCH)
    release = threading.Event()
    started: list[int] = []

    def _blocked(*a: Any, **k: Any) -> pd.DataFrame:
        started.append(1)
        release.wait(10)
        return MSFT_PEERS

    monkeypatch.setattr(us_peers_iv, "get_peers", _blocked)
    slots = us_peers_iv.PROVIDER_WORKERS
    # Start from an idle executor: an earlier test's abandoned request may still hold a slot.
    for _ in range(slots):
        assert us_peers_iv._SLOTS.acquire(timeout=5)
    for _ in range(slots):
        us_peers_iv._SLOTS.release()
    try:
        # Each timed-out call keeps its worker and slot until the request returns.
        for _ in range(slots):
            with pytest.raises(UsPeersIvError) as info:
                asyncio.run(fetch_us_peers("AAPL", timeout_s=0.05))
            assert info.value.error_code == "provider_unavailable"
            assert info.value.error_class == "TimeoutError"
        assert len(started) == slots

        # Saturated: refused at once, and no new thread starts.
        with pytest.raises(UsPeersIvError) as info:
            asyncio.run(fetch_us_peers("AAPL", timeout_s=5))
        assert info.value.error_code == "provider_unavailable"
        assert info.value.error_class == "ExecutorSaturated"
        assert len(started) == slots
    finally:
        release.set()

    # Every slot is returned once the abandoned requests finish.
    for _ in range(slots):
        assert us_peers_iv._SLOTS.acquire(timeout=5)
    for _ in range(slots):
        us_peers_iv._SLOTS.release()


# ---------------------------------------------------------------------------
# Decimal text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (0.27, "0.27"),
        (0.00001, "0.00001"),
        (150.0, "150"),
        (3.1e12, "3100000000000"),
        ("0.3", "0.3"),
        (None, None),
        (float("nan"), None),
        (math.inf, None),
        ("not-a-number", None),
    ],
)
def test_decimal_text_is_exact_or_absent(value: object, expected: str | None) -> None:
    assert _decimal_text(value) == expected

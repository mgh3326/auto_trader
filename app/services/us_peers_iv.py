"""Read-only US same-industry peers and option implied volatility (hk 7203).

Provider: TradingView through the ``tvscreener`` 0.8 library. The endpoints are
anonymous (no account, no credentials). Nothing here writes to the database,
calls a broker, or touches an order module.

Symbol contract: the caller passes a US ticker in the DB dot form (``BRK.B``).
Before any network call the ticker must match the US ticker shape, otherwise it
is refused with ``unsupported_symbol``. The TradingView symbol (``EXCHANGE:TICKER``)
is then resolved by a symbol search that keeps only US primary listings of type
stock or fund. A bare ticker is only confirmed as an equity or ETF by that search.

Provider reads are bounded by a wall-clock timeout so that they fit the MCP tool
deadline. A worker thread whose wait has been cancelled keeps running until the
underlying request returns, so the reads run on a dedicated executor with a fixed
number of slots: a slot is held until its thread actually finishes, and a call
that finds every slot taken is refused as ``provider_unavailable`` without
starting a thread. Abandoned requests therefore cannot exhaust the process-wide
default executor used by the other MCP tools.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import requests

from app.core.symbol import to_db_symbol
from app.services.domain_errors import CallerInputError

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)

SOURCE = "tradingview_tvscreener"
PROVIDER_TIMEOUT_S = 30.0
# Dedicated worker threads for provider reads. Each slot is held until its
# thread finishes, even after the caller has timed out, so this bounds the
# number of abandoned provider requests in flight.
PROVIDER_WORKERS = 4
MAX_PEERS = 50
OPTION_CHAIN_ROWS = 50
US_EXPIRY_TIMEZONE = ZoneInfo("America/New_York")

# DB dot form for US common stocks and ETFs: 1-5 letters with an optional
# one- or two-letter share class (BRK.B, BF.B, SPY). Anything else is refused
# before the network.
US_TICKER_PATTERN = re.compile(r"[A-Z]{1,5}(?:\.[A-Z]{1,2})?")
US_EXCHANGES = frozenset({"NASDAQ", "NYSE", "AMEX", "NYSEARCA", "BATS"})
US_LISTING_TYPES = frozenset({"stock", "fund"})
SEARCH_LIMIT = 20
# tvscreener raises this ValueError for an unknown symbol or one without an
# industry; any other ValueError is a provider or parse fault.
_UNKNOWN_OR_NO_INDUSTRY = re.compile(r" is unknown or has no industry$")

PEERS_BASIS = (
    "same industry by size (TradingView related-symbol rule); "
    "not a supply-chain or ownership link"
)
IV_CAVEATS: tuple[str, ...] = (
    "options_scanner_has_no_last_price_volume_or_open_interest",
    "implied_volatility_is_a_decimal_fraction_0.27_means_27_percent",
    "smile_uses_the_nearest_listed_expiration_on_or_after_today_new_york",
)


class UsPeersIvError(Exception):
    """A closed, caller-safe provider or refusal failure."""

    def __init__(self, error_code: str, error_class: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code
        self.error_class = error_class


_EXECUTOR = ThreadPoolExecutor(
    max_workers=PROVIDER_WORKERS, thread_name_prefix="us-peers-iv"
)
_SLOTS = threading.BoundedSemaphore(PROVIDER_WORKERS)


# The tvscreener and pandas imports are deferred into the calls: this module is
# imported on every MCP profile, and the lazy-import contract keeps pandas and
# numpy unloaded at boot on the lazy profiles (app/mcp_server/lazy_imports.py).


def search_symbols(*args: Any, **kwargs: Any) -> pd.DataFrame:
    from tvscreener import search_symbols as _search_symbols

    return _search_symbols(*args, **kwargs)


def get_peers(*args: Any, **kwargs: Any) -> pd.DataFrame:
    from tvscreener import get_peers as _get_peers

    return _get_peers(*args, **kwargs)


def get_iv_term_structure(*args: Any, **kwargs: Any) -> pd.DataFrame:
    from tvscreener import get_iv_term_structure as _get_iv_term_structure

    return _get_iv_term_structure(*args, **kwargs)


def get_volatility_smile(*args: Any, **kwargs: Any) -> pd.DataFrame:
    from tvscreener import get_volatility_smile as _get_volatility_smile

    return _get_volatility_smile(*args, **kwargs)


def _option_screener(underlying: str) -> Any:
    from tvscreener.core.option import OptionScreener

    return OptionScreener(underlying)


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _check_limit(limit: object) -> int:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_PEERS
    ):
        raise CallerInputError(f"limit must be an integer from 1 to {MAX_PEERS}")
    return limit


def normalize_us_ticker(symbol: object) -> str:
    """Return the DB dot form of a US ticker, or refuse it before any network call."""
    if not isinstance(symbol, str):
        raise UsPeersIvError("unsupported_symbol", "TypeError")
    text = to_db_symbol(symbol.strip().upper())
    if not US_TICKER_PATTERN.fullmatch(text):
        raise UsPeersIvError("unsupported_symbol", "ShapeRefused")
    return text


def _decimal_text(value: object) -> str | None:
    """Exact decimal text for a provider number; ``None`` when absent or not finite."""
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return format(number.normalize(), "f")


def _provider_error(exc: BaseException) -> UsPeersIvError:
    if isinstance(exc, UsPeersIvError):
        return exc
    if isinstance(exc, requests.HTTPError):
        status = getattr(exc.response, "status_code", None)
        if status == 404:
            return UsPeersIvError("no_data", type(exc).__name__)
    return UsPeersIvError("provider_unavailable", type(exc).__name__)


def _resolve_tradingview_symbol(ticker: str) -> str:
    """Find the ``EXCHANGE:TICKER`` of a US primary listing (stock or fund)."""
    try:
        frame = search_symbols(ticker, country="US", limit=SEARCH_LIMIT)
    except Exception as exc:
        raise _provider_error(exc) from None
    if frame is None or frame.empty:
        raise UsPeersIvError("unsupported_symbol", "NotFound")
    for record in frame.to_dict("records"):
        if str(record.get("ticker") or "").upper() != ticker:
            continue
        if record.get("exchange") not in US_EXCHANGES:
            continue
        if record.get("type") not in US_LISTING_TYPES:
            continue
        if record.get("is_primary_listing") not in (True, 1):
            continue
        symbol = record.get("symbol")
        if isinstance(symbol, str) and ":" in symbol:
            return symbol
    raise UsPeersIvError("unsupported_symbol", "NoUsPrimaryListing")


def _peers_sync(ticker: str, limit: int) -> list[dict[str, Any]]:
    tv_symbol = _resolve_tradingview_symbol(ticker)
    try:
        frame = get_peers(tv_symbol, n=limit, by="industry")
    except requests.RequestException as exc:
        raise _provider_error(exc) from None
    except ValueError as exc:
        if _UNKNOWN_OR_NO_INDUSTRY.search(str(exc)):
            raise UsPeersIvError("unsupported_symbol", "NoIndustry") from None
        raise UsPeersIvError("provider_unavailable", type(exc).__name__) from None
    except Exception as exc:
        raise _provider_error(exc) from None
    if frame is None or frame.empty:
        raise UsPeersIvError("no_data", "EmptyResult")
    peers: list[dict[str, Any]] = []
    for record in frame.head(limit).to_dict("records"):
        raw_symbol = str(record.get("symbol") or "")
        peer_ticker = raw_symbol.rsplit(":", 1)[-1].upper()
        if not peer_ticker:
            continue
        peers.append(
            {
                "symbol": to_db_symbol(peer_ticker),
                "name": record.get("description") or None,
                "market_cap": _decimal_text(record.get("market_cap")),
                "industry": record.get("industry") or None,
                "sector": record.get("sector") or None,
            }
        )
    if not peers:
        raise UsPeersIvError("no_data", "NoUsablePeerRows")
    return peers


def _term_rows(frame: pd.DataFrame) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    dropped = 0
    for record in frame.to_dict("records"):
        iv = _decimal_text(record.get("iv"))
        if iv is None:
            dropped += 1
            continue
        rows.append(
            {
                "kind": str(record.get("kind") or ""),
                "tenor": str(record.get("tenor") or ""),
                "days": _decimal_text(record.get("days")),
                "iv": iv,
            }
        )
    return rows, dropped


def _nearest_expiry(tv_symbol: str) -> dt.date:
    """Earliest listed expiration on or after today's New York date."""
    import pandas as pd
    from tvscreener.field.option import OptionField

    today = dt.datetime.now(US_EXPIRY_TIMEZONE).date()
    try:
        screener = _option_screener(tv_symbol)
        screener.where(OptionField.EXPIRATION >= today)
        screener.set_range(0, OPTION_CHAIN_ROWS)
        frame = screener.get()
    except Exception as exc:
        raise _provider_error(exc) from None
    label = OptionField.EXPIRATION.label
    if frame is None or frame.empty or label not in frame.columns:
        raise UsPeersIvError("no_data", "NoListedExpiry")
    expiries = pd.to_datetime(frame[label], errors="coerce").dropna()
    if expiries.empty:
        raise UsPeersIvError("no_data", "NoListedExpiry")
    return expiries.min().date()


def _smile_points(frame: pd.DataFrame) -> tuple[list[dict[str, str]], int]:
    points: list[dict[str, str]] = []
    dropped = 0
    for record in frame.to_dict("records"):
        strike = _decimal_text(record.get("strike"))
        iv = _decimal_text(record.get("iv"))
        if strike is None or iv is None:
            dropped += 1
            continue
        points.append({"strike": strike, "iv": iv})
    return points, dropped


def _iv_sync(ticker: str) -> dict[str, Any]:
    tv_symbol = _resolve_tradingview_symbol(ticker)
    try:
        term_frame = get_iv_term_structure(tv_symbol)
    except Exception as exc:
        raise _provider_error(exc) from None
    term_structure, dropped_term = _term_rows(term_frame)
    if not term_structure:
        raise UsPeersIvError("no_data", "EmptyTermStructure")

    expiry = _nearest_expiry(tv_symbol)
    try:
        smile_frame = get_volatility_smile(tv_symbol, expiry, x="strike")
    except Exception as exc:
        raise _provider_error(exc) from None
    points, dropped_smile = _smile_points(smile_frame)
    if not points:
        raise UsPeersIvError("no_data", "EmptySmile")

    return {
        "term_structure": term_structure,
        "smile": {
            "expiration": expiry.isoformat(),
            "x": "strike",
            "points": points,
        },
        "dropped_nonfinite_points": dropped_term + dropped_smile,
    }


async def _bounded(
    fn: Callable[..., Any],
    *args: Any,
    timeout_s: float,
) -> Any:
    if not _SLOTS.acquire(blocking=False):
        raise UsPeersIvError("provider_unavailable", "ExecutorSaturated")
    try:
        future = _EXECUTOR.submit(fn, *args)
    except Exception:
        _SLOTS.release()
        raise UsPeersIvError("provider_unavailable", "ExecutorUnavailable") from None
    # Release on completion, cancellation or failure of the thread itself, not
    # when the caller stops waiting: an abandoned request keeps its slot.
    future.add_done_callback(lambda _done: _SLOTS.release())
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout_s)
    except UsPeersIvError:
        raise
    except TimeoutError:
        raise UsPeersIvError("provider_unavailable", "TimeoutError") from None
    except Exception as exc:
        raise _provider_error(exc) from None


async def fetch_us_peers(
    symbol: object,
    limit: int = 10,
    *,
    timeout_s: float = PROVIDER_TIMEOUT_S,
) -> dict[str, Any]:
    """Same-industry peers of a US ticker, largest market cap first."""
    checked_limit = _check_limit(limit)
    ticker = normalize_us_ticker(symbol)
    peers = await _bounded(_peers_sync, ticker, checked_limit, timeout_s=timeout_s)
    return {
        "success": True,
        "symbol": ticker,
        "peers": peers,
        "count": len(peers),
        "source": SOURCE,
        "basis": PEERS_BASIS,
        "fetched_at": _now_iso(),
    }


async def fetch_us_option_iv(
    symbol: object,
    *,
    timeout_s: float = PROVIDER_TIMEOUT_S,
) -> dict[str, Any]:
    """IV term structure and the nearest-expiry smile of a US ticker's options."""
    ticker = normalize_us_ticker(symbol)
    result = await _bounded(_iv_sync, ticker, timeout_s=timeout_s)
    return {
        "success": True,
        "symbol": ticker,
        "term_structure": result["term_structure"],
        "smile": result["smile"],
        "dropped_nonfinite_points": result["dropped_nonfinite_points"],
        "caveats": list(IV_CAVEATS),
        "source": SOURCE,
        "fetched_at": _now_iso(),
    }


__all__ = [
    "IV_CAVEATS",
    "PEERS_BASIS",
    "PROVIDER_TIMEOUT_S",
    "SOURCE",
    "UsPeersIvError",
    "fetch_us_option_iv",
    "fetch_us_peers",
    "normalize_us_ticker",
]

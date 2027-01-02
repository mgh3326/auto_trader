# app/services/yahoo.py
from __future__ import annotations

import asyncio
import logging
import threading
import urllib.error
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import yfinance as yf

from app.core.config import settings
from app.core.log_sanitize import safe_log_value
from app.core.symbol import to_yahoo_symbol
from app.monitoring import (
    build_yfinance_tracing_session,
    drop_shared_yfinance_session,
)

logger = logging.getLogger(__name__)
_YFINANCE_LOCK = threading.Lock()


def _flatten_cols(df: pd.DataFrame) -> pd.DataFrame:
    """('open','NVDA') → open  처럼 1단 컬럼으로 변환"""
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0].lower() for c in df.columns]  # level-0 만 취함
    else:
        df.columns = [c.lower() for c in df.columns]
    return df


def _bucket_key(period: str, bucket_date) -> tuple[int, int, int]:
    normalized_period = str(period or "").strip().lower()
    if normalized_period == "day":
        return (bucket_date.year, bucket_date.month, bucket_date.day)
    if normalized_period == "week":
        iso = bucket_date.isocalendar()
        return (iso.year, iso.week, 0)
    if normalized_period == "month":
        return (bucket_date.year, bucket_date.month, 0)
    raise ValueError("period must be one of ['day', 'week', 'month']")


def _fast_info_get(info: Any, *keys: str) -> Any:
    for key in keys:
        try:
            value = getattr(info, key, None)
        except Exception as exc:
            # yfinance fast_info computes fields lazily on attribute access; a
            # transient internal failure (e.g. "'NoneType' object is not
            # subscriptable") must degrade this field to None rather than crash
            # the whole quote (ROB-365 bug 2). Crumb/auth errors still bubble so
            # the caller's fresh-session retry can fire.
            if _is_crumb_auth_error(exc):
                raise
            value = None
        if value is None and hasattr(info, "get"):
            try:
                value = info.get(key)
            except Exception:
                value = None
        if value is not None:
            return value
    return None


def _to_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


_CRUMB_RETRY_MAX = 1


@contextmanager
def yfinance_tracing_session() -> Iterator[Any]:
    """Yield the shared yfinance session while holding ``_YFINANCE_LOCK``.

    The session is not closed here; a crumb retry drops it instead. Keep this
    wrapper local so that tests which monkeypatch
    build_yfinance_tracing_session in this module still take effect.
    """
    with _YFINANCE_LOCK:
        yield build_yfinance_tracing_session()


def _is_crumb_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
        return True
    msg = str(exc).lower()
    return "invalid crumb" in msg or "invalid cookie" in msg


async def fetch_ohlcv(
    ticker: str,
    days: int = 100,
    period: str = "day",
    end_date: datetime | None = None,
    *,
    prepost: bool = False,
    empty_ok: bool = False,
) -> pd.DataFrame:
    normalized_period = str(period or "").strip().lower()

    # ROB-922: prepost=True must never read/write the closed-candle cache — the
    # cache is built from regular-session-only data (_filter_closed_buckets_nyse),
    # so mixing in extended-hours candles would silently corrupt it.
    if (
        not empty_ok
        and not prepost
        and normalized_period in {"day", "week", "month"}
        and settings.yahoo_ohlcv_cache_enabled
    ):
        from app.services import yahoo_ohlcv_cache as yahoo_ohlcv_cache_service

        cached = await yahoo_ohlcv_cache_service.get_closed_candles(
            ticker,
            count=days,
            period=normalized_period,
            raw_fetcher=_fetch_cache_raw,
            end_date=end_date,
        )
        if cached is not None:
            return cached

    raw = await _fetch_ohlcv_raw(
        ticker=ticker,
        days=days,
        period=normalized_period,
        end_date=end_date,
        prepost=prepost,
        empty_ok=empty_ok,
    )
    if normalized_period in {"day", "week", "month"}:
        return _filter_closed_buckets_nyse(raw, normalized_period)
    return raw


async def _fetch_cache_raw(
    *, ticker: str, days: int, period: str, end_date: datetime | None
) -> pd.DataFrame:
    """Fetch cache data with the cache flow's keyword-only callback contract."""
    return await _fetch_ohlcv_raw(
        ticker=ticker, days=days, period=period, end_date=end_date
    )


async def fetch_52w_high_date(ticker: str) -> date | None:
    """ROB-440: date of the 52-week high (max daily ``high`` over ~1y) for US
    undervalued_breakout date-recency. None on any error / empty (fail-closed)."""
    try:
        df = await fetch_ohlcv(ticker, days=260, period="day")
    except Exception as exc:  # noqa: BLE001 — fail-closed
        logger.warning("52w-high-date fetch failed %s: %s", ticker, exc)
        return None
    if df is None or df.empty or "high" not in df.columns or "date" not in df.columns:
        return None
    try:
        hi_idx = df["high"].idxmax()
        value = df.loc[hi_idx, "date"]
    except Exception:  # noqa: BLE001 — fail-closed
        return None
    return value if isinstance(value, date) else None


async def _fetch_ohlcv_raw(
    ticker: str,
    days: int = 100,
    period: str = "day",
    end_date: datetime | None = None,
    *,
    prepost: bool = False,
    empty_ok: bool = False,
) -> pd.DataFrame:
    period_map = {"day": "1d", "week": "1wk", "month": "1mo", "1h": "60m"}
    if period not in period_map:
        raise ValueError(f"period must be one of {list(period_map.keys())}")

    yahoo_ticker = to_yahoo_symbol(ticker)
    end = (end_date.date() if end_date else datetime.now(UTC).date()) + timedelta(
        days=1
    )
    multiplier = {"day": 2, "week": 10, "month": 40, "1h": 2}.get(period, 2)
    start = end - timedelta(days=days * multiplier)

    # ROB-922: prepost=False (default) omits the kwarg entirely so the
    # yf.download call stays byte-identical to the pre-ROB-922 signature.
    extra_kwargs: dict[str, Any] = {"prepost": True} if prepost else {}

    last_exc: BaseException | None = None
    for attempt in range(_CRUMB_RETRY_MAX + 1):
        try:

            def _download() -> pd.DataFrame:
                with yfinance_tracing_session() as session:
                    return yf.download(
                        yahoo_ticker,
                        start=start,
                        end=end,
                        interval=period_map[period],
                        progress=False,
                        auto_adjust=False,
                        session=session,
                        **extra_kwargs,
                    )

            df = await asyncio.to_thread(_download)
            df = _flatten_cols(df).reset_index(names="date")
            df = (
                df.assign(date=lambda d: pd.to_datetime(d["date"]).dt.date)
                .loc[:, ["date", "open", "high", "low", "close", "volume"]]
                .tail(days)
                .reset_index(drop=True)
            )
            if df.empty:
                if empty_ok:
                    return df
                raise ValueError(f"{ticker} OHLCV not found")
            return df
        except Exception as exc:
            last_exc = exc
            if _is_crumb_auth_error(exc) and attempt < _CRUMB_RETRY_MAX:
                logger.warning(
                    "Yahoo crumb/auth error for %s OHLCV (attempt %d/%d), retrying: %s",
                    safe_log_value(yahoo_ticker),
                    attempt + 1,
                    _CRUMB_RETRY_MAX + 1,
                    exc,
                )
                drop_shared_yfinance_session()
                continue
            raise

    raise last_exc  # type: ignore[misc]


def _filter_closed_buckets_nyse(
    df: pd.DataFrame,
    period: str,
    now: datetime | None = None,
) -> pd.DataFrame:
    if df.empty or "date" not in df.columns:
        return df

    normalized_period = str(period or "").strip().lower()
    if normalized_period not in {"day", "week", "month"}:
        return df

    from app.services import yahoo_ohlcv_cache as yahoo_ohlcv_cache_service

    last_closed_bucket = yahoo_ohlcv_cache_service.get_last_closed_bucket_nyse(
        normalized_period,
        now,
    )
    parsed_dates = pd.to_datetime(df["date"], errors="coerce")
    valid_mask = parsed_dates.notna()
    bucket_keys = parsed_dates.loc[valid_mask].dt.date.map(
        lambda bucket_date: _bucket_key(normalized_period, bucket_date)
    )
    target_key = _bucket_key(normalized_period, last_closed_bucket)
    keep_mask = pd.Series(False, index=df.index)
    keep_mask.loc[valid_mask] = bucket_keys <= target_key
    return df.loc[keep_mask].sort_values("date").reset_index(drop=True)


def _fetch_fast_info_sync(ticker: str) -> dict[str, Any]:
    yahoo_ticker = to_yahoo_symbol(ticker)
    last_exc: BaseException | None = None

    for attempt in range(_CRUMB_RETRY_MAX + 1):
        try:
            with yfinance_tracing_session() as session:
                info = yf.Ticker(yahoo_ticker, session=session).fast_info
                # FastInfo is lazy — each attribute access performs the HTTP
                # request, so the payload is materialized inside the
                # with-block, where the request runs under _YFINANCE_LOCK.
                # (ROB-416: reading it after a session had been closed degraded
                # every field to None.)
                return {
                    "symbol": ticker,
                    "previous_close": _to_float_or_none(
                        _fast_info_get(
                            info,
                            "regular_market_previous_close",
                            "regularMarketPreviousClose",
                            "previous_close",
                            "previousClose",
                        )
                    ),
                    "open": _to_float_or_none(_fast_info_get(info, "open")),
                    "high": _to_float_or_none(
                        _fast_info_get(info, "day_high", "dayHigh")
                    ),
                    "low": _to_float_or_none(_fast_info_get(info, "day_low", "dayLow")),
                    "close": _to_float_or_none(
                        _fast_info_get(
                            info,
                            "last_price",
                            "lastPrice",
                            "regular_market_price",
                            "regularMarketPrice",
                        )
                    ),
                    "volume": _to_int_or_none(
                        _fast_info_get(info, "last_volume", "lastVolume", "volume")
                    ),
                }
        except Exception as exc:
            last_exc = exc
            if _is_crumb_auth_error(exc) and attempt < _CRUMB_RETRY_MAX:
                logger.warning(
                    "Yahoo crumb/auth error for %s (attempt %d/%d), retrying with fresh session: %s",
                    yahoo_ticker,
                    attempt + 1,
                    _CRUMB_RETRY_MAX + 1,
                    exc,
                )
                drop_shared_yfinance_session()
                continue
            raise

    raise last_exc  # type: ignore[misc]


def _fetch_price_sync(ticker: str) -> pd.DataFrame:
    """Blocking Yahoo fast_info call for single ticker."""
    fast_info = _fetch_fast_info_sync(ticker)
    row = {
        "code": ticker,  # DB 형식 유지
        "date": datetime.now(UTC).date(),
        "time": datetime.now(UTC).time(),
        "open": fast_info.get("open") or 0.0,
        "high": fast_info.get("high") or 0.0,
        "low": fast_info.get("low") or 0.0,
        "close": fast_info.get("close") or 0.0,
        "volume": fast_info.get("volume") or 0,
        "value": 0,
    }
    return pd.DataFrame([row]).set_index("code")


async def fetch_price(ticker: str) -> pd.DataFrame:
    """미국 장중 현재가(15분 지연) 1행 DF – yfinance fast_info"""
    return await asyncio.to_thread(_fetch_price_sync, ticker)


async def fetch_fast_info(ticker: str) -> dict[str, Any]:
    return await asyncio.to_thread(_fetch_fast_info_sync, ticker)


def _fetch_prepost_quote_sync(ticker: str) -> dict[str, Any] | None:
    """ROB-922: last extended-session (pre/post-market) 1-minute bar for
    ``ticker``, or ``None`` when today's prepost data is empty (fail-closed —
    never fabricate a quote)."""
    yahoo_ticker = to_yahoo_symbol(ticker)
    last_exc: BaseException | None = None

    for attempt in range(_CRUMB_RETRY_MAX + 1):
        try:
            with yfinance_tracing_session() as session:
                df = yf.Ticker(yahoo_ticker, session=session).history(
                    period="1d", interval="1m", prepost=True
                )
            if df is None or df.empty:
                return None
            df = _flatten_cols(df.reset_index())
            last_row = df.iloc[-1].to_dict()
            price = _to_float_or_none(last_row.get("close"))
            if price is None:
                return None
            ts_col = "datetime" if "datetime" in df.columns else "date"
            quote_asof: str | None = None
            ts_raw = last_row.get(ts_col)
            if ts_raw is not None:
                ts = pd.Timestamp(ts_raw)
                ts = ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)
                quote_asof = ts.isoformat()
            return {
                "symbol": ticker,
                "price": price,
                "quote_asof": quote_asof,
                "volume": _to_int_or_none(last_row.get("volume")),
            }
        except Exception as exc:
            last_exc = exc
            if _is_crumb_auth_error(exc) and attempt < _CRUMB_RETRY_MAX:
                logger.warning(
                    "Yahoo crumb/auth error for %s prepost quote (attempt %d/%d), retrying: %s",
                    safe_log_value(yahoo_ticker),
                    attempt + 1,
                    _CRUMB_RETRY_MAX + 1,
                    exc,
                )
                drop_shared_yfinance_session()
                continue
            raise

    raise last_exc  # type: ignore[misc]


async def fetch_prepost_quote(ticker: str) -> dict[str, Any] | None:
    """ROB-922: opt-in extended-hours (pre/post-market) last quote from Yahoo's
    1-minute prepost bars. Returns ``None`` when no extended-session data is
    available (never fabricated) — callers fall back to their existing quote
    source."""
    return await asyncio.to_thread(_fetch_prepost_quote_sync, ticker)


def _roe_to_percent(raw_roe: Any) -> float | None:
    """ROB-440: yfinance ``returnOnEquity`` is a fraction (0.35 = 35%); the screener
    (high_yield_value ``roe >= 15``) and KR Naver ROE are both in percent. Convert
    to percent; return None for missing/non-numeric so the row stays fail-closed
    (a null ROE keeps high_yield_value preparing, never fabricated)."""
    if raw_roe is None or isinstance(raw_roe, bool):
        return None
    try:
        return float(raw_roe) * 100.0
    except (TypeError, ValueError):
        return None


async def fetch_fundamental_info(ticker: str) -> dict:
    yahoo_ticker = to_yahoo_symbol(ticker)

    def _fetch_sync() -> dict:
        last_exc: BaseException | None = None
        for attempt in range(_CRUMB_RETRY_MAX + 1):
            try:
                with yfinance_tracing_session() as session:
                    info = yf.Ticker(yahoo_ticker, session=session).info
                return {
                    "PER": info.get("trailingPE"),
                    "PBR": info.get("priceToBook"),
                    "EPS": info.get("trailingEps"),
                    "BPS": info.get("bookValue"),
                    "Dividend Yield": info.get("trailingAnnualDividendYield"),
                    # ROB-440: ROE (percent) from the same .info call (no extra
                    # request) unblocks US high_yield_value (already US-active,
                    # ROB-427 PR3) which was empty because roe was never populated.
                    "ROE": _roe_to_percent(info.get("returnOnEquity")),
                    # ROB-440 Part 2: 52-week high/low (price) from the same .info
                    # call → market_valuation high_52w/low_52w populated → US
                    # undervalued_breakout (proximity: close >= high_52w * 0.95).
                    "yearHigh": info.get("fiftyTwoWeekHigh"),
                    "yearLow": info.get("fiftyTwoWeekLow"),
                    # ROB-440: marketCap from the same .info call (no extra request)
                    # → market_valuation.market_cap populated so the screener cand_cap
                    # ordering prefers liquid US names (was symbol-order with null cap).
                    "marketCap": info.get("marketCap"),
                }
            except Exception as exc:
                last_exc = exc
                if _is_crumb_auth_error(exc) and attempt < _CRUMB_RETRY_MAX:
                    logger.warning(
                        "Yahoo crumb/auth error for %s fundamentals (attempt %d/%d), retrying: %s",
                        yahoo_ticker,
                        attempt + 1,
                        _CRUMB_RETRY_MAX + 1,
                        exc,
                    )
                    drop_shared_yfinance_session()
                    continue
                raise
        raise last_exc  # type: ignore[misc]

    return await asyncio.to_thread(_fetch_sync)

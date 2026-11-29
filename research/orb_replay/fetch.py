"""Alpaca SIP 1-minute bars: ``GET /v2/stocks/bars`` for one session at a time.

Only ``https://data.alpaca.markets`` is contacted, with ``follow_redirects=False``
and no retry. Keys come from the environment names AT already uses
(``ALPACA_DATA_API_KEY_ID`` / ``ALPACA_DATA_API_SECRET_KEY``). Errors name the
environment variables and HTTP status only; keys and response bodies are never
included in an exception message.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .rules import ET, Bar

ALLOWED_HOST = "data.alpaca.markets"
BARS_URL = f"https://{ALLOWED_HOST}/v2/stocks/bars"
QUOTES_URL = f"https://{ALLOWED_HOST}/v2/stocks/quotes"
KEY_ENV = "ALPACA_DATA_API_KEY_ID"
SECRET_ENV = "ALPACA_DATA_API_SECRET_KEY"
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_PAGES_PER_SESSION = 200
_UTC = ZoneInfo("UTC")


class FetchError(RuntimeError):
    """A request, response or payload did not meet the fetch contract."""


class MissingCredentials(RuntimeError):
    """One or both Alpaca data environment variables are unset or blank."""


def assert_allowed_url(url: httpx.URL) -> None:
    """Refuse any URL outside the single allowed host before a request is sent."""
    if url.scheme != "https":
        raise FetchError("alpaca data requests must use https")
    if url.host != ALLOWED_HOST:
        raise FetchError("alpaca data request host is not allowed")
    if url.port not in (None, 443):
        raise FetchError("alpaca data request port is not allowed")
    if url.userinfo:
        raise FetchError("alpaca data request must not carry userinfo")


def load_credentials(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Return ``(key_id, secret)``. The error names missing variables, never values."""
    source = os.environ if environ is None else environ
    key_id = (source.get(KEY_ENV) or "").strip()
    secret = (source.get(SECRET_ENV) or "").strip()
    missing = [
        name for name, value in ((KEY_ENV, key_id), (SECRET_ENV, secret)) if not value
    ]
    if missing:
        raise MissingCredentials("missing environment variables: " + ", ".join(missing))
    return key_id, secret


def session_window_utc(session_date: date) -> tuple[str, str]:
    """RFC 3339 UTC bounds for 09:30 ET to 10:01 ET on ``session_date``.

    The end is one minute past the 10:00 exit bar; the engine filters the window
    itself, so the request bounds are only a fetch hint.
    """
    start = datetime(
        session_date.year, session_date.month, session_date.day, 9, 30, tzinfo=ET
    )
    end = datetime(
        session_date.year, session_date.month, session_date.day, 10, 1, tzinfo=ET
    )
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return start.astimezone(_UTC).strftime(fmt), end.astimezone(_UTC).strftime(fmt)


def _price(raw: Mapping[str, Any], key: str) -> Decimal:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise FetchError(f"bar field {key} is not a number")
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise FetchError(f"bar field {key} is not a number") from exc


def parse_bar(raw: Mapping[str, Any]) -> Bar:
    """Convert one Alpaca bar object (``t``, ``o``, ``h``, ``l``, ``c``, ``v``)."""
    stamp = raw.get("t")
    if not isinstance(stamp, str):
        raise FetchError("bar timestamp is missing")
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise FetchError("bar timestamp is not RFC 3339") from exc
    if moment.tzinfo is None:
        raise FetchError("bar timestamp has no timezone")
    moment = moment.astimezone(ET)
    if moment.second or moment.microsecond:
        raise FetchError("bar timestamp is not on a whole minute")
    volume_raw = raw.get("v")
    volume: Decimal | None = None
    if volume_raw is not None:
        volume = _price(raw, "v")
    return Bar(
        start=moment,
        open=_price(raw, "o"),
        high=_price(raw, "h"),
        low=_price(raw, "l"),
        close=_price(raw, "c"),
        volume=volume,
    )


def _decode(text: str) -> Mapping[str, Any]:
    try:
        payload = json.loads(text, parse_float=Decimal)
    except ValueError as exc:
        raise FetchError("alpaca response is not JSON") from exc
    if not isinstance(payload, dict):
        raise FetchError("alpaca response is not a JSON object")
    return payload


def fetch_session_bars(
    client: httpx.Client,
    *,
    symbols: Sequence[str],
    session_date: date,
    key_id: str,
    secret: str,
) -> dict[str, list[Bar]]:
    """All 1-minute SIP bars for each symbol on one session, paged to the end."""
    if not symbols:
        raise ValueError("at least one symbol is required")
    start, end = session_window_utc(session_date)
    params: dict[str, str] = {
        "symbols": ",".join(symbols),
        "timeframe": "1Min",
        "feed": "sip",
        "adjustment": "raw",
        "start": start,
        "end": end,
        "sort": "asc",
        "limit": "10000",
    }
    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
    }
    assert_allowed_url(httpx.URL(BARS_URL))
    collected: dict[str, list[Bar]] = {symbol: [] for symbol in symbols}
    seen_tokens: set[str] = set()
    page_token: str | None = None
    for _ in range(MAX_PAGES_PER_SESSION):
        request_params = dict(params)
        if page_token is not None:
            request_params["page_token"] = page_token
        try:
            response = client.get(
                BARS_URL,
                params=request_params,
                headers=headers,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise FetchError(f"alpaca request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise FetchError(
                f"alpaca bars request failed: HTTP {response.status_code} "
                f"for session {session_date.isoformat()}"
            )
        payload = _decode(response.text)
        bars_obj = payload.get("bars")
        if bars_obj is None:
            bars_obj = {}
        if not isinstance(bars_obj, dict):
            raise FetchError("alpaca response bars field is not an object")
        for symbol, rows in bars_obj.items():
            if not isinstance(rows, list):
                raise FetchError("alpaca response symbol rows are not a list")
            collected.setdefault(symbol, [])
            for row in rows:
                if not isinstance(row, dict):
                    raise FetchError("alpaca response bar is not an object")
                collected[symbol].append(parse_bar(row))
        next_token = payload.get("next_page_token")
        if not next_token:
            break
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise FetchError("alpaca pagination token repeated or malformed")
        seen_tokens.add(next_token)
        page_token = next_token
    else:
        raise FetchError("alpaca pagination exceeded the page limit")
    return {
        symbol: sorted(bars, key=lambda bar: bar.start)
        for symbol, bars in collected.items()
    }


def fetch_session_quotes(
    client: httpx.Client,
    *,
    symbol: str,
    session_date: date,
    key_id: str,
    secret: str,
) -> list[dict[str, Any]]:
    """Fetch read-only historical SIP quotes for the ORB decision window."""
    start = datetime(
        session_date.year, session_date.month, session_date.day, 9, 35, tzinfo=ET
    )
    end = datetime(
        session_date.year, session_date.month, session_date.day, 10, 0, 1, tzinfo=ET
    )
    params: dict[str, str] = {
        "symbols": symbol,
        "start": start.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": end.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "feed": "sip",
        "sort": "asc",
        "limit": "10000",
    }
    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
    }
    assert_allowed_url(httpx.URL(QUOTES_URL))
    collected: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    page_token: str | None = None
    for _ in range(MAX_PAGES_PER_SESSION):
        request_params = dict(params)
        if page_token is not None:
            request_params["page_token"] = page_token
        try:
            response = client.get(
                QUOTES_URL,
                params=request_params,
                headers=headers,
                follow_redirects=False,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise FetchError(
                f"alpaca quote request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code != 200:
            raise FetchError(
                f"alpaca quotes request failed: HTTP {response.status_code} "
                f"for session {session_date.isoformat()}"
            )
        payload = _decode(response.text)
        quotes_obj = payload.get("quotes") or {}
        if not isinstance(quotes_obj, dict):
            raise FetchError("alpaca response quotes field is not an object")
        rows = quotes_obj.get(symbol, [])
        if not isinstance(rows, list):
            raise FetchError("alpaca response symbol quotes are not a list")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("t"), str):
                raise FetchError("alpaca response quote is malformed")
            collected.append(row)
        next_token = payload.get("next_page_token")
        if not next_token:
            break
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise FetchError("alpaca quote pagination token repeated or malformed")
        seen_tokens.add(next_token)
        page_token = next_token
    else:
        raise FetchError("alpaca quote pagination exceeded the page limit")
    return collected


def build_client() -> httpx.Client:
    """The production client: no redirects, bounded timeout."""
    return httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS)

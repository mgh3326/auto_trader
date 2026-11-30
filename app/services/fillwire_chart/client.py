"""Read client for the fillwire chart API (hk 7491).

Chart readers (``get_ohlcv`` canonical read, retro/v1 ``get_bars``) ask this
client first and fall back to the DB on any error. The wire shape below is a
stub against the documented contract of hk 7490; reconcile the path, query and
response fields with that contract when it lands. A shape mismatch fails
closed (``bad_response``) and therefore only ever falls back to the DB.

Read-only: one ``GET``, bearer auth, no redirects, no proxy, one overall
deadline over the request and the body read, a capped body, and strict JSON
types. The base URL and token are operator settings and are never logged.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from app.core.config import settings as default_settings

CHART_BARS_PATH: Final = "/v1/chart/bars"
MARKETS: Final = frozenset({"kr", "us", "crypto"})
TIMEFRAMES: Final = frozenset({"1m", "1d"})
REASONS: Final = frozenset(
    {"disabled", "not_configured", "timeout", "transport", "http_error", "bad_response"}
)
_LOOPBACK_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
# Upper bound on the decoded response body; larger bodies fail closed.
MAX_BODY_BYTES: Final = 4 * 1024 * 1024
# Decimal bounds: the most significant digit at most 10**15, at most 12 places
# after the point, and at most 40 significant digits. ``format(value, "f")``
# of an accepted value is therefore short and bounded.
_MAX_ADJUSTED_EXPONENT: Final = 15
_MIN_EXPONENT: Final = -12
_MAX_SIGNIFICANT_DIGITS: Final = 40


class FillwireChartError(Exception):
    """A fillwire read that could not be served; ``reason`` is a closed code."""

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            raise ValueError("fillwire chart reason outside the closed vocabulary")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FillwireBar:
    """One bar as served by fillwire. A field the API omits stays ``None``."""

    time: datetime
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal | None
    source: str | None
    venue: str | None


def fillwire_chart_enabled(cfg: Any = None) -> bool:
    """True only when the operator set ``FILLWIRE_CHART_API_ENABLED`` to exactly true."""
    cfg = default_settings if cfg is None else cfg
    return getattr(cfg, "FILLWIRE_CHART_API_ENABLED", False) is True


def _base_url(raw: str) -> str:
    value = (raw or "").strip().rstrip("/")
    if not value:
        raise FillwireChartError("not_configured")
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        username, password = parts.username, parts.password
    except ValueError as exc:  # e.g. an unclosed IPv6 bracket
        raise FillwireChartError("not_configured") from exc
    if username or password or parts.query or parts.fragment:
        raise FillwireChartError("not_configured")
    if parts.scheme == "https" and host:
        return value
    if parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return value
    raise FillwireChartError("not_configured")


def _rfc3339(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise FillwireChartError("bad_response")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise FillwireChartError("bad_response") from exc
    if not parsed.is_finite():
        raise FillwireChartError("bad_response")
    exponent = parsed.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or exponent < _MIN_EXPONENT
        or parsed.adjusted() > _MAX_ADJUSTED_EXPONENT
        or len(parsed.as_tuple().digits) > _MAX_SIGNIFICANT_DIGITS
    ):
        raise FillwireChartError("bad_response")
    return parsed


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise FillwireChartError("bad_response")
    return value.strip()


def _time_utc(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise FillwireChartError("bad_response")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FillwireChartError("bad_response") from exc
    if parsed.tzinfo is None:
        raise FillwireChartError("bad_response")
    return parsed.astimezone(UTC)


def parse_bars(body: Any, *, limit: int) -> list[FillwireBar]:
    """Strict parse of the ``{"bars": [...]}`` body.

    Any malformed row fails the whole response, and so does a row count above
    the requested ``limit``.
    """
    if not isinstance(body, dict) or not isinstance(body.get("bars"), list):
        raise FillwireChartError("bad_response")
    items = body["bars"]
    if len(items) > limit:
        raise FillwireChartError("bad_response")
    bars: list[FillwireBar] = []
    for item in items:
        if not isinstance(item, dict) or "close" not in item:
            raise FillwireChartError("bad_response")
        bars.append(
            FillwireBar(
                time=_time_utc(item.get("time")),
                open=_decimal_or_none(item.get("open")),
                high=_decimal_or_none(item.get("high")),
                low=_decimal_or_none(item.get("low")),
                close=_decimal_or_none(item.get("close")),
                volume=_decimal_or_none(item.get("volume")),
                source=_text_or_none(item.get("source")),
                venue=_text_or_none(item.get("venue")),
            )
        )
    return bars


async def _read_capped(response: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise FillwireChartError("bad_response")
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_bars(
    *,
    market: str,
    symbol: str,
    timeframe: str,
    limit: int,
    start: datetime | None = None,
    end: datetime | None = None,
    cfg: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[FillwireBar]:
    """Fetch bars from fillwire, or raise :class:`FillwireChartError` with a closed reason."""
    cfg = default_settings if cfg is None else cfg
    if not fillwire_chart_enabled(cfg):
        raise FillwireChartError("disabled")
    if market not in MARKETS or timeframe not in TIMEFRAMES:
        raise FillwireChartError("bad_response")
    base = _base_url(cfg.FILLWIRE_CHART_API_BASE_URL)
    token = (cfg.FILLWIRE_CHART_API_TOKEN or "").strip()
    if not token:
        raise FillwireChartError("not_configured")

    params: dict[str, str] = {
        "market": market,
        "symbol": symbol,
        "tf": timeframe,
        "limit": str(int(limit)),
    }
    if start is not None:
        params["start"] = _rfc3339(start)
    if end is not None:
        params["end"] = _rfc3339(end)

    try:
        request = httpx.Request(
            "GET",
            base + CHART_BARS_PATH,
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    except (httpx.InvalidURL, ValueError, UnicodeError) as exc:
        raise FillwireChartError("not_configured") from exc

    deadline = float(cfg.FILLWIRE_CHART_API_TIMEOUT_SECONDS)
    try:
        async with asyncio.timeout(deadline):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(deadline),
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                response = await client.send(request, stream=True)
                try:
                    if response.status_code != 200:
                        raise FillwireChartError("http_error")
                    raw = await _read_capped(response)
                finally:
                    await response.aclose()
    except FillwireChartError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise FillwireChartError("timeout") from exc
    except httpx.HTTPError as exc:
        raise FillwireChartError("transport") from exc

    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise FillwireChartError("bad_response") from exc
    return parse_bars(body, limit=int(limit))

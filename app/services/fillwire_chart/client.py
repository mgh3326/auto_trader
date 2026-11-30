"""Read client for the fillwire chart API (hk 7491).

Chart readers (``get_ohlcv`` canonical read, retro/v1 ``get_bars``) ask this
client first and fall back to the DB on any error. The wire shape below is a
stub against the documented contract of hk 7490; reconcile the path, query and
response fields with that contract when it lands. A shape mismatch fails
closed (``bad_response``) and therefore only ever falls back to the DB.

Read-only: one ``GET``, bearer auth, no redirects, no proxy, short timeout.
The base URL and token are operator settings and are never logged or echoed.
"""

from __future__ import annotations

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
    parts = urlsplit(value)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise FillwireChartError("not_configured")
    host = (parts.hostname or "").lower()
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        pass
    else:
        raise FillwireChartError("not_configured")
    return value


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


def parse_bars(body: Any) -> list[FillwireBar]:
    """Strict parse of the ``{"bars": [...]}`` body; any malformed row fails all."""
    if not isinstance(body, dict) or not isinstance(body.get("bars"), list):
        raise FillwireChartError("bad_response")
    bars: list[FillwireBar] = []
    for item in body["bars"]:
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

    timeout = httpx.Timeout(float(cfg.FILLWIRE_CHART_API_TIMEOUT_SECONDS))
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = await client.get(
                base + CHART_BARS_PATH,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
    except httpx.TimeoutException as exc:
        raise FillwireChartError("timeout") from exc
    except httpx.HTTPError as exc:
        raise FillwireChartError("transport") from exc

    if response.status_code != 200:
        raise FillwireChartError("http_error")
    try:
        body = json.loads(response.text, parse_float=str)
    except ValueError as exc:
        raise FillwireChartError("bad_response") from exc
    return parse_bars(body)

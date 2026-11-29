"""Manual, fail-soft USD-M public WebSocket versus REST quote recorder."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

import httpx
import websockets

from app.services.brokers.binance.errors import BinanceLiveHostBlocked
from app.services.brokers.binance.usdm_quote_shadow.host_allowlist import (
    USDM_PUBLIC_QUOTE_REST_URL,
    USDM_PUBLIC_QUOTE_STREAM_URL,
    assert_quote_rest_url,
    assert_quote_stream_url,
)
from app.services.brokers.binance.usdm_quote_shadow.parsing import (
    SYMBOLS,
    FrameError,
    parse_frame,
)

logger = logging.getLogger(__name__)
ENABLE_ENV: Final[str] = "BINANCE_USDM_QUOTE_COMPARE_ENABLED"


class CollectorDisabled(RuntimeError):
    """The exact-string opt-in gate is off."""


@dataclass(frozen=True, slots=True)
class QuoteState:
    event_time: str
    received_at: str
    received_ms: int
    bid: str
    ask: str


class JsonlRecorder:
    """Append-only UTC-daily rows. JSON decimal values remain strings."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)

    def append(self, row: dict[str, Any]) -> None:
        day = (
            datetime.fromisoformat(row["comparison_at"])
            .astimezone(UTC)
            .strftime("%Y%m%d")
        )
        path = self._directory / f"binance_usdm_quote_compare-{day}.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
            stream.flush()


def _utc_iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, UTC).isoformat()


def _decimal_string(value: Decimal) -> str:
    return format(value, "f")


def _spread(bid: str | None, ask: str | None) -> str | None:
    if bid is None or ask is None:
        return None
    return _decimal_string(Decimal(ask) - Decimal(bid))


def _mid(bid: str, ask: str) -> Decimal:
    return (Decimal(bid) + Decimal(ask)) / Decimal(2)


async def open_market_socket(url: str) -> Any:
    assert_quote_stream_url(url)
    asked = urlsplit(url)
    ws = await websockets.connect(
        url, proxy=None, max_size=2**20, open_timeout=10, ping_interval=20
    )
    request = getattr(ws, "request", None)
    host = (getattr(request, "headers", {}).get("Host") or "").split(":")[0]
    path = (getattr(request, "path", "") or "").split("?", 1)[0]
    if host != asked.hostname or path != asked.path:
        await ws.close()
        raise BinanceLiveHostBlocked("public stream redirect refused")
    return ws


def build_stream_url(channel: str) -> str:
    if channel not in {"bookTicker", "aggTrade"}:
        raise ValueError("only bookTicker and aggTrade are supported")
    path = "/public/stream" if channel == "bookTicker" else "/market/stream"
    channels = "/".join(f"{symbol.lower()}@{channel}" for symbol in SYMBOLS)
    url = f"{USDM_PUBLIC_QUOTE_STREAM_URL}{path}?{urlencode({'streams': channels})}"
    assert_quote_stream_url(url)
    return url


class UsdmQuoteCompareCollector:
    def __init__(
        self,
        recorder: JsonlRecorder,
        *,
        connect=open_market_socket,
        clock_ms=lambda: int(time.time() * 1000),
        rest_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._recorder = recorder
        self._connect = connect
        self._clock_ms = clock_ms
        self._rest = rest_client or httpx.AsyncClient(
            timeout=5.0, follow_redirects=False, trust_env=False
        )
        self._owns_rest = rest_client is None
        self._books: dict[str, QuoteState] = {}
        self._trades: dict[str, dict[str, str]] = {}
        self._reconnect_gaps: dict[str, list[int]] = defaultdict(list)
        self._last_disconnect_ms: dict[str, int] = {}
        self.stop = asyncio.Event()
        self._initial_books = asyncio.Event()
        self.stats = {
            "frames": 0,
            "malformed": 0,
            "reconnects": 0,
            "rows": 0,
            "errors": 0,
        }

    async def close(self) -> None:
        if self._owns_rest:
            await self._rest.aclose()

    def handle_frame(self, raw: str | bytes, received_ms: int | None = None) -> None:
        received_ms = self._clock_ms() if received_ms is None else received_ms
        try:
            event = parse_frame(raw)
        except FrameError:
            self.stats["malformed"] += 1
            return
        self.stats["frames"] += 1
        if event.channel == "bookTicker":
            self._books[event.symbol] = QuoteState(
                event_time=_utc_iso(event.event_time_ms),
                received_at=_utc_iso(received_ms),
                received_ms=received_ms,
                bid=event.bid or "",
                ask=event.ask or "",
            )
            if all(symbol in self._books for symbol in SYMBOLS):
                self._initial_books.set()
        else:
            self._trades[event.symbol] = {
                "event_time": _utc_iso(event.event_time_ms),
                "received_at": _utc_iso(received_ms),
                "price": event.trade_price or "",
            }

    async def _rest_quote(self, symbol: str) -> dict[str, Any]:
        url = USDM_PUBLIC_QUOTE_REST_URL
        assert_quote_rest_url(url)
        requested_ms = self._clock_ms()
        try:
            response = await self._rest.get(url, params={"symbol": symbol})
            responded_ms = self._clock_ms()
            if response.is_redirect:
                raise BinanceLiveHostBlocked("public REST redirect refused")
            response.raise_for_status()
            body = response.json()
            if (
                type(body) is not dict
                or body.get("symbol") != symbol
                or type(body.get("bidPrice")) is not str
                or type(body.get("askPrice")) is not str
            ):
                raise ValueError("unexpected public bookTicker body")
            bid = _positive_decimal(body["bidPrice"])
            ask = _positive_decimal(body["askPrice"])
            return {
                "bid": bid,
                "ask": ask,
                "request_at": _utc_iso(requested_ms),
                "response_at": _utc_iso(responded_ms),
                "error": None,
            }
        except (
            Exception
        ) as exc:  # fail-soft; exception text may contain request details
            self.stats["errors"] += 1
            logger.warning(
                "USD-M public REST quote unavailable symbol=%s error=%s",
                symbol,
                type(exc).__name__,
            )
            return {
                "bid": None,
                "ask": None,
                "request_at": _utc_iso(requested_ms),
                "response_at": _utc_iso(self._clock_ms()),
                "error": type(exc).__name__,
            }

    async def record_comparison(
        self, *, comparison_ms: int | None = None
    ) -> list[dict[str, Any]]:
        comparison_ms = self._clock_ms() if comparison_ms is None else comparison_ms
        comparison_at = _utc_iso(comparison_ms)
        rows: list[dict[str, Any]] = []
        for symbol in SYMBOLS:
            book = self._books.get(symbol)
            rest = await self._rest_quote(symbol)
            ws_bid = book.bid if book else None
            ws_ask = book.ask if book else None
            diff_bp = None
            if book is not None and rest["bid"] is not None and rest["ask"] is not None:
                rest_mid = _mid(rest["bid"], rest["ask"])
                if rest_mid > 0:
                    with localcontext() as context:
                        context.prec = 50
                        diff_bp = _decimal_string(
                            (_mid(book.bid, book.ask) - rest_mid)
                            / rest_mid
                            * Decimal(10_000)
                        )
            trade = self._trades.get(symbol)
            row = {
                "source": "binance_usdm_public_reference",
                "symbol": symbol,
                "comparison_at": comparison_at,
                "ws_bid": ws_bid,
                "ws_ask": ws_ask,
                "ws_event_at": book.event_time if book else None,
                "ws_received_at": book.received_at if book else None,
                "ws_staleness_ms": max(0, comparison_ms - book.received_ms)
                if book
                else None,
                "ws_spread": _spread(ws_bid, ws_ask),
                "ws_trade_price": trade["price"] if trade else None,
                "ws_trade_event_at": trade["event_time"] if trade else None,
                "ws_trade_received_at": trade["received_at"] if trade else None,
                "rest_bid": rest["bid"],
                "rest_ask": rest["ask"],
                "rest_request_at": rest["request_at"],
                "rest_response_at": rest["response_at"],
                "rest_error": rest["error"],
                "rest_spread": _spread(rest["bid"], rest["ask"]),
                "ws_mid_vs_rest_mid_bp": diff_bp,
                "reconnect_gaps_since_previous_row_ms": self._reconnect_gaps.pop(
                    symbol, []
                ),
            }
            try:
                self._recorder.append(row)
            except OSError:
                self.stats["errors"] += 1
                logger.warning("USD-M comparison append failed symbol=%s", symbol)
            else:
                self.stats["rows"] += 1
            rows.append(row)
        return rows

    async def collect_stream(self, channel: str) -> None:
        url = build_stream_url(channel)
        delay = 0.5
        while not self.stop.is_set():
            try:
                assert_quote_stream_url(url)
                ws = await self._connect(url)
                if channel in self._last_disconnect_ms:
                    gap_ms = max(
                        0, self._clock_ms() - self._last_disconnect_ms[channel]
                    )
                    for symbol in SYMBOLS:
                        self._reconnect_gaps[symbol].append(gap_ms)
                    self.stats["reconnects"] += 1
                delay = 0.5
                async with ws:
                    async for raw in ws:
                        self.handle_frame(raw)
                        if self.stop.is_set():
                            return
            except asyncio.CancelledError:
                raise
            except BinanceLiveHostBlocked:
                raise
            except Exception as exc:  # public observation is fail-soft
                logger.warning(
                    "USD-M public WS disconnected error=%s", type(exc).__name__
                )
            self._last_disconnect_ms[channel] = self._clock_ms()
            if not self.stop.is_set():
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def run(self, *, duration_s: float | None, once: bool = False) -> None:
        stream_tasks = [
            asyncio.create_task(self.collect_stream(channel))
            for channel in ("bookTicker", "aggTrade")
        ]
        try:
            if once:
                try:
                    await asyncio.wait_for(self._initial_books.wait(), timeout=3.0)
                except TimeoutError:
                    pass
                await self.record_comparison()
                return
            if duration_s is None:
                raise ValueError("duration is required unless once is true")
            end = asyncio.get_running_loop().time() + duration_s
            next_close = _next_four_hour_close(datetime.now(UTC))
            while asyncio.get_running_loop().time() < end:
                seconds = max(0.0, (next_close - datetime.now(UTC)).total_seconds())
                remaining = end - asyncio.get_running_loop().time()
                if seconds > remaining:
                    await asyncio.sleep(remaining)
                    break
                await asyncio.sleep(seconds)
                await self.record_comparison()
                next_close += timedelta(hours=4)
        finally:
            self.stop.set()
            for task in stream_tasks:
                task.cancel()
            await asyncio.gather(*stream_tasks, return_exceptions=True)
            await self.close()


def _positive_decimal(value: Any) -> str:
    if type(value) is not str:
        raise ValueError("price is not a decimal string")
    parsed = Decimal(value)
    if not parsed.is_finite() or parsed <= 0:
        raise ValueError("price is not positive and finite")
    return value


def _next_four_hour_close(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    hour = now.hour - now.hour % 4 + 4
    date = now.replace(minute=0, second=0, microsecond=0)
    return (
        date.replace(hour=0) + timedelta(days=1)
        if hour >= 24
        else date.replace(hour=hour)
    )


def require_enabled(environ: dict[str, str] | Any) -> None:
    if environ.get(ENABLE_ENV) != "true":
        raise CollectorDisabled(f"{ENABLE_ENV} must be exactly 'true'")

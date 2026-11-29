"""Strict parsing for documented Binance USD-M public market frames."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")


class FrameError(ValueError):
    """A public stream frame is malformed or outside the configured universe."""


@dataclass(frozen=True, slots=True)
class MarketEvent:
    symbol: str
    channel: str
    event_time_ms: int
    transaction_time_ms: int | None
    bid: str | None = None
    ask: str | None = None
    trade_price: str | None = None


def _decimal(value: Any, name: str) -> str:
    if type(value) is not str:
        raise FrameError(f"{name} must be a decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise FrameError(f"{name} must be a decimal string") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise FrameError(f"{name} must be positive and finite")
    return value


def _integer(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise FrameError(f"{name} must be a non-negative integer")
    return value


def parse_frame(raw: str | bytes) -> MarketEvent:
    try:
        envelope = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FrameError("invalid JSON") from exc
    if type(envelope) is not dict or type(envelope.get("data")) is not dict:
        raise FrameError("combined stream envelope required")
    data = envelope["data"]
    symbol = data.get("s")
    if type(symbol) is not str or symbol not in SYMBOLS:
        raise FrameError("unexpected symbol")
    event_type = data.get("e")
    channel = (
        "bookTicker"
        if event_type == "bookTicker"
        else "aggTrade"
        if event_type == "aggTrade"
        else None
    )
    if channel is None or envelope.get("stream") != f"{symbol.lower()}@{channel}":
        raise FrameError("combined stream name does not match event")
    event_ms = _integer(data.get("E"), "E")
    trans_ms = data.get("T")
    if trans_ms is not None:
        trans_ms = _integer(trans_ms, "T")
    if channel == "bookTicker":
        return MarketEvent(
            symbol=symbol,
            channel="bookTicker",
            event_time_ms=event_ms,
            transaction_time_ms=trans_ms,
            bid=_decimal(data.get("b"), "b"),
            ask=_decimal(data.get("a"), "a"),
        )
    if channel == "aggTrade":
        return MarketEvent(
            symbol=symbol,
            channel="aggTrade",
            event_time_ms=event_ms,
            transaction_time_ms=trans_ms,
            trade_price=_decimal(data.get("p"), "p"),
        )
    raise FrameError("unsupported event type")

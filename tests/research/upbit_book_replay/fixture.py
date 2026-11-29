"""Synthetic recorder lines for the hk 6024 replay tests (no real market data)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from research.upbit_book_replay.records import NS, format_ns

BASE_S = int(datetime(2026, 11, 17, tzinfo=UTC).timestamp())
BASE = BASE_S * NS


def at(seconds: float) -> int:
    return BASE + int(round(seconds * NS))


def book(t: float, bids, asks, market: str = "KRW-XRP") -> dict:
    units = [
        {
            "ask_price": float(a[0]),
            "bid_price": float(b[0]),
            "ask_size": float(a[1]),
            "bid_size": float(b[1]),
        }
        for a, b in zip(asks, bids, strict=True)
    ]
    return {
        "kind": "orderbook",
        "market": market,
        "exchange_timestamp": at(t) // 1_000_000,
        "received_at": format_ns(at(t)),
        "raw": {
            "type": "orderbook",
            "code": market,
            "timestamp": at(t) // 1_000_000,
            "orderbook_units": units,
            "level": 0.0,
            "stream_type": "REALTIME",
        },
    }


_SEQ = [1_000]


def trade(
    t: float,
    price: float,
    qty: float,
    aggressor: str,
    market: str = "KRW-XRP",
    seq: int | None = None,
    stream: str = "REALTIME",
) -> dict:
    if seq is None:
        _SEQ[0] += 1
        seq = _SEQ[0]
    return {
        "kind": "trade",
        "market": market,
        "exchange_timestamp": at(t) // 1_000_000,
        "received_at": format_ns(at(t)),
        "raw": {
            "type": "trade",
            "code": market,
            "timestamp": at(t) // 1_000_000,
            "trade_price": float(price),
            "trade_volume": float(qty),
            "ask_bid": aggressor,
            "sequential_id": seq,
            "stream_type": stream,
        },
    }


def marker(t: float, kind: str, market: str = "KRW-XRP") -> dict:
    return {"kind": kind, "market": market, "received_at": format_ns(at(t))}


def lines(records: list[dict]) -> list[bytes]:
    return [json.dumps(r).encode() + b"\n" for r in records]


# A plain two-level-deep XRP book: bid 2,999 / ask 3,001 (spread 2 ticks).
BIDS = [(2999, 100), (2998, 100), (2997, 100)]
ASKS = [(3001, 100), (3002, 100), (3003, 100)]

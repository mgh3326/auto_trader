"""Pure Upbit orderbook judgement for one market (hk 7356).

Input is one element of the public ``GET /v1/orderbook`` response, decoded with
numbers kept as text so prices and sizes stay exact decimals. Upbit documents the
row ``timestamp`` as the query time, not the time the book last changed
(https://docs.upbit.com/kr/reference/list-orderbooks; hk 6371), so a fresh row
proves the read is current, not that the book moved.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.upbit_exec_candidates import contracts as c

_BP = Decimal("10000")
_Q2 = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class BookView:
    market: str
    received_at: datetime
    exchange_time: datetime | None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    spread_bp: Decimal | None = None
    #: "bid_10bp" -> KRW notional within the band; lower bound when truncated.
    depth_krw: dict[str, Decimal] = field(default_factory=dict)
    depth_truncated: dict[str, bool] = field(default_factory=dict)
    units: int = 0
    reasons: tuple[str, ...] = ()
    detail: str | None = None

    def as_dict(self) -> dict[str, object]:
        def text(value: Decimal | None) -> str | None:
            return None if value is None else format(value, "f")

        return {
            "received_at": self.received_at.isoformat(),
            "exchange_time": (
                None if self.exchange_time is None else self.exchange_time.isoformat()
            ),
            "exchange_time_basis": "upbit_query_time",
            "best_bid": text(self.best_bid),
            "best_ask": text(self.best_ask),
            "spread_bp": text(self.spread_bp),
            "depth_krw": {k: format(v, "f") for k, v in self.depth_krw.items()},
            "depth_truncated": dict(self.depth_truncated),
            "units": self.units,
            "reasons": list(self.reasons),
            "detail": self.detail,
        }


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _exchange_time(value: Any) -> datetime | None:
    stamp = _decimal(value)
    if stamp is None or stamp <= 0 or stamp != stamp.to_integral_value():
        return None
    try:
        return datetime.fromtimestamp(int(stamp) / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def unavailable(market: str, received_at: datetime, detail: str) -> BookView:
    return BookView(
        market=market,
        received_at=received_at,
        exchange_time=None,
        reasons=(c.REASON_BOOK_UNAVAILABLE,),
        detail=detail,
    )


def judge(
    market: str, row: Mapping[str, Any] | None, received_at: datetime
) -> BookView:
    """Best bid/ask, spread, depth within the bands and closed book reasons."""
    if row is None:
        return unavailable(market, received_at, "market_absent_from_response")
    exchange_time = _exchange_time(row.get("timestamp"))
    units_raw = row.get("orderbook_units")
    if not isinstance(units_raw, list) or not units_raw:
        return unavailable(market, received_at, "no_orderbook_units")

    bids: list[tuple[Decimal, Decimal]] = []
    asks: list[tuple[Decimal, Decimal]] = []
    for unit in units_raw:
        if not isinstance(unit, Mapping):
            return unavailable(market, received_at, "malformed_unit")
        for side, price_key, size_key in (
            (bids, "bid_price", "bid_size"),
            (asks, "ask_price", "ask_size"),
        ):
            price = _decimal(unit.get(price_key))
            size = _decimal(unit.get(size_key))
            if price is None or size is None or price < 0 or size < 0:
                return unavailable(market, received_at, "malformed_unit")
            if price > 0 and size > 0:
                side.append((price, size))
    if not bids or not asks:
        return unavailable(market, received_at, "empty_side")
    best_bid = max(price for price, _ in bids)
    best_ask = min(price for price, _ in asks)
    if best_bid >= best_ask:
        return unavailable(market, received_at, "locked_or_crossed")

    mid = (best_bid + best_ask) / 2
    spread_bp = ((best_ask - best_bid) / mid * _BP).quantize(_Q2)
    depth: dict[str, Decimal] = {}
    truncated: dict[str, bool] = {}
    deepest_bid = min(price for price, _ in bids)
    deepest_ask = max(price for price, _ in asks)
    for band in c.DEPTH_BANDS_BP:
        bid_floor = mid * (1 - Decimal(band) / _BP)
        ask_cap = mid * (1 + Decimal(band) / _BP)
        depth[f"bid_{band}bp"] = sum(
            (p * s for p, s in bids if p >= bid_floor), Decimal(0)
        )
        depth[f"ask_{band}bp"] = sum(
            (p * s for p, s in asks if p <= ask_cap), Decimal(0)
        )
        # Every returned level sits inside the band: deeper levels may exist,
        # so the sum is a lower bound.
        truncated[f"bid_{band}bp"] = deepest_bid >= bid_floor
        truncated[f"ask_{band}bp"] = deepest_ask <= ask_cap

    reasons: list[str] = []
    if exchange_time is None or abs(received_at - exchange_time) > c.BOOK_MAX_SKEW:
        reasons.append(c.REASON_STALE_BOOK)
    if spread_bp > c.SPREAD_WIDE_BP:
        reasons.append(c.REASON_SPREAD_WIDE)
    band = c.DEPTH_JUDGE_BAND_BP
    if min(depth[f"bid_{band}bp"], depth[f"ask_{band}bp"]) < c.DEPTH_THIN_KRW:
        reasons.append(c.REASON_DEPTH_THIN)
    return BookView(
        market=market,
        received_at=received_at,
        exchange_time=exchange_time,
        best_bid=best_bid,
        best_ask=best_ask,
        spread_bp=spread_bp,
        depth_krw=depth,
        depth_truncated=truncated,
        units=len(units_raw),
        reasons=tuple(reasons),
    )

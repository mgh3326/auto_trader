"""Pure price ranking: relative strength vs KRW-BTC and 24h traded value (hk 7356).

The rank is a sort key for watching, not an order priority. A value that cannot
be measured is ``None`` with a closed reason and never ranks as zero.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from app.services.upbit_exec_candidates import contracts as c

_PCT = Decimal("100")
_QUANT = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class PriceInputs:
    """Stored one-minute bar facts for one market, read for one anchor."""

    market: str
    end_time: datetime | None
    end_close: Decimal | None
    #: lookback name -> (start bar time, start close) or ``None`` when absent.
    starts: Mapping[str, tuple[datetime, Decimal] | None]
    value_sum: Decimal | None
    bar_count: int
    null_quote_volume: int


@dataclass(frozen=True, slots=True)
class PriceScore:
    market: str
    end_time: datetime | None
    end_close: Decimal | None
    returns_pct: dict[str, Decimal | None]
    relative_strength_pp: dict[str, Decimal | None]
    strength_rank: dict[str, int | None]
    traded_value_24h_krw: Decimal | None
    value_rank_24h: int | None
    unknown: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        def text(value: Decimal | None) -> str | None:
            return None if value is None else format(value, "f")

        return {
            "end_bar_time": None
            if self.end_time is None
            else self.end_time.isoformat(),
            "end_close": text(self.end_close),
            "returns_pct": {k: text(v) for k, v in self.returns_pct.items()},
            "relative_strength_pp": {
                k: text(v) for k, v in self.relative_strength_pp.items()
            },
            "strength_rank": dict(self.strength_rank),
            "traded_value_24h_krw": text(self.traded_value_24h_krw),
            "value_rank_24h": self.value_rank_24h,
            "unknown": dict(self.unknown),
        }


def _return_pct(start: Decimal, end: Decimal) -> Decimal | None:
    if start <= 0 or not start.is_finite() or not end.is_finite():
        return None
    return ((end / start) - 1) * _PCT


def competition_ranks(values: Mapping[str, Decimal | None]) -> dict[str, int | None]:
    """1 = largest; ties share a rank (1, 2, 2, 4); ``None`` stays unranked."""
    known = sorted(
        ((v, m) for m, v in values.items() if v is not None),
        key=lambda item: (-item[0], item[1]),
    )
    ranks: dict[str, int | None] = dict.fromkeys(values)
    previous: Decimal | None = None
    rank = 0
    for position, (value, market) in enumerate(known, start=1):
        if previous is None or value != previous:
            rank = position
            previous = value
        ranks[market] = rank
    return ranks


def score(inputs: Iterable[PriceInputs]) -> dict[str, PriceScore]:
    rows = {item.market: item for item in inputs}
    names = [name for name, _ in c.LOOKBACKS]

    returns: dict[str, dict[str, Decimal | None]] = {}
    unknown: dict[str, dict[str, str]] = {}
    for market, item in rows.items():
        returns[market] = {}
        unknown[market] = {}
        for name in names:
            start = item.starts.get(name)
            if item.end_close is None:
                returns[market][name] = None
                unknown[market][f"return_{name}"] = c.PRICE_NO_RECENT_BAR
            elif start is None:
                returns[market][name] = None
                unknown[market][f"return_{name}"] = c.PRICE_NO_START_BAR
            else:
                value = _return_pct(start[1], item.end_close)
                returns[market][name] = value
                if value is None:
                    unknown[market][f"return_{name}"] = c.PRICE_INVALID_CLOSE

    benchmark = returns.get(c.BENCHMARK_MARKET, {})
    strength: dict[str, dict[str, Decimal | None]] = {}
    for market in rows:
        strength[market] = {}
        for name in names:
            own = returns[market].get(name)
            bench = benchmark.get(name)
            if own is None:
                strength[market][name] = None
            elif bench is None:
                strength[market][name] = None
                unknown[market][f"relative_strength_{name}"] = c.PRICE_BENCHMARK_UNKNOWN
            else:
                strength[market][name] = (own - bench).quantize(_QUANT)

    values: dict[str, Decimal | None] = {}
    for market, item in rows.items():
        if item.null_quote_volume:
            values[market] = None
            unknown[market]["traded_value_24h"] = c.PRICE_VALUE_NULL_QUOTE_VOLUME
        elif item.starts.get("24h") is None or item.value_sum is None:
            # Without a bar at the window start the store cannot show the whole
            # window was collected; a partial sum would rank too low.
            values[market] = None
            unknown[market]["traded_value_24h"] = c.PRICE_VALUE_COVERAGE_INCOMPLETE
        else:
            values[market] = item.value_sum

    strength_ranks = {
        name: competition_ranks({m: strength[m][name] for m in rows}) for name in names
    }
    value_ranks = competition_ranks(values)

    return {
        market: PriceScore(
            market=market,
            end_time=item.end_time,
            end_close=item.end_close,
            returns_pct={
                k: (None if v is None else v.quantize(_QUANT))
                for k, v in returns[market].items()
            },
            relative_strength_pp=strength[market],
            strength_rank={name: strength_ranks[name][market] for name in names},
            traded_value_24h_krw=values[market],
            value_rank_24h=value_ranks[market],
            unknown=unknown[market],
        )
        for market, item in rows.items()
    }


def select_candidates(scores: Mapping[str, PriceScore], limit: int) -> list[str]:
    """Union of the top ``limit`` by each strength rank and by 24h value.

    Returned in market order: the snapshot lists candidates, it does not rank
    them for orders.
    """
    chosen: set[str] = set()
    names = [name for name, _ in c.LOOKBACKS]
    for name in names:
        chosen.update(
            m
            for m, s in scores.items()
            if s.strength_rank[name] is not None and s.strength_rank[name] <= limit
        )
    chosen.update(
        m
        for m, s in scores.items()
        if s.value_rank_24h is not None and s.value_rank_24h <= limit
    )
    return sorted(chosen)

"""Assemble the market-context response (hk 8849)."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from collections.abc import Callable, Mapping
from typing import Literal

from app.schemas.research_market_context import MarketContext, MarketContextPart
from app.services.market_context import crypto, kr
from app.services.market_context.engine import (
    PartSpec,
    resolve_part,
    unsupported_part,
)

# An as_of this close to the read time is "live": a value fetched now is known now.
LIVE_TOLERANCE = dt.timedelta(minutes=2)
FUTURE_TOLERANCE = dt.timedelta(seconds=30)
REQUEST_BUDGET_SECONDS = 20.0

PART_NAMES = (
    "funding_rate",
    "open_interest",
    "symbol_investor_flow",
    "market_investor_flow",
    "program_trading",
    "short_credit",
)
_KR_SYMBOL = re.compile(r"[0-9]{6}")

Market = Literal["kr", "crypto"]
SpecFactory = Callable[[Market, str, bool], Mapping[str, PartSpec | MarketContextPart]]


class AsOfInFuture(ValueError):
    """``as_of`` is later than the read time; nothing can be known then."""


def normalize_symbol(market: Market, symbol: str) -> str:
    text = symbol.strip().upper()
    if market == "kr" and text.isdigit():
        return text.zfill(6)
    return text


def default_specs(
    market: Market, symbol: str, live: bool
) -> dict[str, PartSpec | MarketContextPart]:
    """Per part: the spec to resolve, or the unsupported part to return as is."""
    other = unsupported_part("market_not_supported")
    specs: dict[str, PartSpec | MarketContextPart] = {}
    if market == "crypto":
        pair = crypto.usdm_symbol(symbol)
        if pair is None:
            bad = unsupported_part("symbol_not_supported")
            specs["funding_rate"] = bad
            specs["open_interest"] = bad
        else:
            specs["funding_rate"] = crypto.funding_spec(pair, live=live)
            specs["open_interest"] = crypto.open_interest_spec(pair, live=live)
        for name in PART_NAMES[2:]:
            specs[name] = other
        return specs
    specs["funding_rate"] = other
    specs["open_interest"] = other
    if _KR_SYMBOL.fullmatch(symbol):
        specs["symbol_investor_flow"] = kr.symbol_flow_spec(symbol)
        specs["short_credit"] = kr.short_credit_spec(symbol)
    else:
        bad = unsupported_part("symbol_not_supported")
        specs["symbol_investor_flow"] = bad
        specs["short_credit"] = bad
    specs["market_investor_flow"] = kr.market_flow_spec()
    specs["program_trading"] = kr.program_trading_spec()
    return specs


async def read_market_context(
    market: Market,
    symbol: str,
    as_of: dt.datetime | None,
    *,
    spec_factory: SpecFactory = default_specs,
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    monotonic: Callable[[], float] = time.monotonic,
    budget_seconds: float = REQUEST_BUDGET_SECONDS,
) -> MarketContext:
    read_at = now()
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if as_of is not None and as_of > read_at + FUTURE_TOLERANCE:
        raise AsOfInFuture
    live = as_of is None or read_at - as_of <= LIVE_TOLERANCE
    effective = read_at if as_of is None or live else as_of.astimezone(dt.UTC)
    normalized = normalize_symbol(market, symbol)
    deadline = monotonic() + budget_seconds
    specs = spec_factory(market, normalized, live)

    async def one(name: str) -> MarketContextPart:
        spec = specs[name]
        if isinstance(spec, MarketContextPart):
            return spec
        return await resolve_part(
            spec,
            as_of=effective,
            live=live,
            deadline=deadline,
            now=now,
            monotonic=monotonic,
        )

    parts = dict(
        zip(
            PART_NAMES, await asyncio.gather(*(one(n) for n in PART_NAMES)), strict=True
        )
    )
    return MarketContext(
        market=market,
        symbol=normalized,
        as_of=effective,
        read_at=now(),
        live=live,
        provider_calls=sum(p.provider_calls for p in parts.values()),
        **parts,
    )

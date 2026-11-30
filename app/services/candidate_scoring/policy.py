"""Versioned scoring rules used to build runs and evaluate stored runs."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from app.services.candidate_scoring.ranking import FactorRule, Side

Market = Literal["kr", "us", "upbit", "binance"]
MARKETS = ("kr", "us", "upbit", "binance")
# Scoring uses Binance USD-M futures; hk 7464 stores Binance spot plans.
LEVEL_PLAN_UNSUPPORTED_MARKETS = frozenset({"binance"})
DEFAULT_CONFIG = (
    Path(__file__).resolve().parents[3] / "config/candidate_scoring_v1.toml"
)


@dataclass(frozen=True)
class Policy:
    version: str
    horizons: Mapping[str, tuple[int, ...]]
    cost_bps: Mapping[str, Decimal]
    factors: Mapping[Side, Mapping[str, FactorRule]]
    minimum_rank_readiness: Decimal
    holdings_stale_after_days: int
    required_buy_factors: Mapping[str, tuple[str, ...]]
    # Factor that orders parking holdings on the cash-raising board.
    cash_raising_order_factor: str = "turnover"


def load_policy(path: Path = DEFAULT_CONFIG) -> Policy:
    with path.open("rb") as config:
        raw = tomllib.load(config)
    version = raw["version"]
    if not isinstance(version, str) or not version.strip():
        raise ValueError("a scoring policy version is required")
    horizons = {market: tuple(raw["horizons"][market]) for market in MARKETS}
    for values in horizons.values():
        if not values or any(type(value) is not int or value <= 0 for value in values):
            raise ValueError("evaluation horizons must be positive integers")
        if tuple(sorted(set(values))) != values:
            raise ValueError("evaluation horizons must be unique and increasing")
    costs = {market: Decimal(raw["cost_bps"][market]) for market in MARKETS}
    if any(not value.is_finite() or value < 0 for value in costs.values()):
        raise ValueError("evaluation costs must be finite and nonnegative")
    buy: dict[str, FactorRule] = {}
    sell: dict[str, FactorRule] = {}
    for name, (weight, buy_direction, sell_direction) in raw["factors"].items():
        buy[name] = FactorRule(Decimal(weight), buy_direction)
        sell[name] = FactorRule(Decimal(weight), sell_direction)
    if not buy:
        raise ValueError("a scoring policy needs factors")
    readiness = Decimal(raw.get("minimum_rank_readiness", "0"))
    if not readiness.is_finite() or not 0 <= readiness <= 1:
        raise ValueError("minimum rank readiness must be in [0, 1]")
    stale_days = raw.get("holdings_stale_after_days", 7)
    if type(stale_days) is not int or stale_days <= 0:
        raise ValueError("holdings stale age must be a positive number of days")
    configured_required = raw.get("required_buy_factors")
    required_buy = {}
    for market in MARKETS:
        names = configured_required[market] if configured_required is not None else []
        if (
            not isinstance(names, list)
            or any(not isinstance(name, str) or name not in buy for name in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError(
                f"{market} required buy factors must be unique policy factors"
            )
        required_buy[market] = tuple(names)
    cash_raising = raw.get("cash_raising", {}).get("order_factor", "turnover")
    if not isinstance(cash_raising, str) or cash_raising not in buy:
        raise ValueError("the cash-raising order factor must be a policy factor")
    return Policy(
        version,
        horizons,
        costs,
        {"buy": buy, "sell": sell},
        readiness,
        stale_days,
        required_buy,
        cash_raising,
    )

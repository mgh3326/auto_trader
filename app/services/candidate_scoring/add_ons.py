"""Read-only add-on evidence and account-level research comparison."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Literal

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.price_factors import Bar
from app.services.kr_decision_close import AUCTION_PROVISIONAL
from app.services.level_plans.vocabulary import (
    CRYPTO_STALE_AFTER_DAYS,
    EQUITY_STALE_AFTER_DAYS,
    live_batch_predicate,
)

AddOnReason = Literal[
    "holdings_incomplete",
    "holdings_stale",
    "price_missing",
    "price_stale",
    "buy_not_ready",
    "thesis_broken",
    "below_invalidation",
    "lot_cost_unproven",
    "at_or_below_no_add_floor",
    "new_buy_higher_or_tied",
    "cash_higher_or_tied",
    "another_add_on_higher",
]
# Cross-sectional scores are fractional percentiles; the midpoint represents
# a neutral research comparator, without implying a cash yield or funding.
CASH_SCORE = Fraction(1, 2)


@dataclass(frozen=True)
class AccountHoldings:
    observed_at: datetime
    complete: bool
    holdings: Mapping[str, Mapping[str, Any]]


@dataclass
class AddOnInputs:
    accounts: dict[str, AccountHoldings] = field(default_factory=dict)
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    no_add_floor_pct: Decimal | None = None
    discovered_buys: set[str] = field(default_factory=set)


_PLAN = text(f"""
    SELECT DISTINCT ON (p.symbol) p.symbol, p.stop_price, p.invalidation_price,
           p.thesis_state, p.valid_until
    FROM public.level_plans p
    JOIN public.level_plan_batches b ON b.id = p.batch_id AND b.market = p.market
    WHERE p.market = :market AND p.symbol IN :symbols AND p.side = 'reduce'
      AND b.cutoff_at < :cutoff AND p.data_cutoff < :cutoff
      AND b.observed_at < :cutoff AND {live_batch_predicate("b")}
      AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
               THEN pg_xact_commit_timestamp(p.xmin) < :cutoff ELSE false END
    ORDER BY p.symbol, b.observed_at DESC, p.plan_version DESC
""").bindparams(bindparam("symbols", expanding=True))

_SECTOR = {
    market: text(f"""
        SELECT symbol, sector_id FROM public.{market}_symbol_universe
        WHERE symbol IN :symbols AND sector_id IS NOT NULL AND sector_updated_at < :cutoff
    """).bindparams(bindparam("symbols", expanding=True))
    for market in ("kr", "us")
}


async def load_add_on_evidence(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    held: set[str],
    bars: Mapping[str, Sequence[Bar]],
    inputs: AddOnInputs,
) -> None:
    params = {"market": market, "cutoff": cutoff, "symbols": sorted(held)}
    plans = {row["symbol"]: row for row in (await db.execute(_PLAN, params)).mappings()}
    sectors = {}
    if market in _SECTOR:
        sectors = dict(
            (await db.execute(_SECTOR[market], {**params, "symbols": sorted(bars)}))
            .tuples()
            .all()
        )
    if market == "kr":
        from app.services.trading_policy_service import load_trading_policy

        inputs.no_add_floor_pct = Decimal(
            str(load_trading_policy().daily_plan.no_add_floor_pct)
        )
    latest = {symbol: series[-1] for symbol, series in bars.items() if series}
    prices = fresh_prices(latest, market, cutoff)
    for symbol in sorted(held):
        price = prices.get(symbol)
        plan = plans.get(symbol, {})
        thesis = plan.get("thesis_state") or "unreviewed"
        levels = (
            [
                level
                for field in ("stop_price", "invalidation_price")
                if (level := positive(plan.get(field))) is not None
            ]
            if plan.get("valid_until") and plan["valid_until"] > cutoff
            else []
        )
        stop = max(levels, default=None)
        reason: AddOnReason | None = None
        if price is None:
            reason = "price_stale" if symbol in latest else "price_missing"
        elif thesis == "broken":
            reason = "thesis_broken"
        elif stop is not None and price.close <= stop:
            reason = "below_invalidation"
        inputs.evidence[symbol] = {
            "reason": reason,
            "price_as_of": price.event_at.isoformat() if price else None,
            "close": str(price.close) if price else None,
            "thesis_state": thesis,
            "stop_or_invalidation": str(stop) if stop is not None else None,
            "downside_pct": str(100 * (1 - Fraction(stop) / Fraction(price.close)))
            if stop is not None and price is not None
            else None,
            "post_add_concentration": {
                ref: concentration(symbol, account.holdings, prices, sectors)
                for ref, account in inputs.accounts.items()
                if symbol in account.holdings and account.complete
            },
        }


def positive(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def fresh_prices(
    bars: Mapping[str, Bar], market: str, cutoff: datetime
) -> dict[str, Bar]:
    age = CRYPTO_STALE_AFTER_DAYS if market == "upbit" else EQUITY_STALE_AFTER_DAYS
    return {
        symbol: bar
        for symbol, bar in bars.items()
        if bar.event_at < cutoff
        and cutoff - bar.event_at <= timedelta(days=age)
        and (
            bar.first_observed_at < cutoff
            or bar.first_observed_at == cutoff
            and bar.source == AUCTION_PROVISIONAL
        )
        and bar.close.is_finite()
        and bar.close > 0
    }


def concentration(
    symbol: str,
    quantities: Mapping[str, Mapping[str, Any]],
    prices: Mapping[str, Bar],
    sectors: Mapping[str, int],
) -> dict[str, Any]:
    """Coefficients for (exposure + add_notional) / (holdings + add_notional)."""
    values = {}
    for key, holding in quantities.items():
        price = prices.get(key)
        quantity = positive(holding["quantity"])
        if price is not None and quantity is not None:
            values[key] = Fraction(price.close) * Fraction(quantity)
    total = (
        sum(values.values(), Fraction()) if values.keys() == quantities.keys() else None
    )
    sector = sectors.get(symbol)
    sector_value = (
        sum(
            (value for key, value in values.items() if sectors[key] == sector),
            Fraction(),
        )
        if sector is not None
        and total is not None
        and quantities.keys() <= sectors.keys()
        else None
    )
    return {
        "basis": "marked_holdings_plus_add_notional",
        "holdings_notional": str(total) if total is not None else None,
        "symbol_notional": str(values[symbol]) if symbol in values else None,
        "sector_id": sector,
        "sector_notional": str(sector_value) if sector_value is not None else None,
    }


def compare_accounts(
    buy: Sequence[dict[str, Any]],
    inputs: AddOnInputs,
    cutoff: datetime,
    holdings_age: int,
) -> dict[str, Any]:
    no_add_floor_pct = inputs.no_add_floor_pct
    ranked = {row["symbol"]: row for row in buy if row["rank"] is not None}
    comparison = {}
    for ref, account in sorted(inputs.accounts.items()):
        reason: AddOnReason | None = None
        if not account.complete:
            reason = "holdings_incomplete"
        elif cutoff - account.observed_at > timedelta(days=holdings_age):
            reason = "holdings_stale"
        new = (
            next(
                (
                    row
                    for key, row in ranked.items()
                    if key not in account.holdings and key in inputs.discovered_buys
                ),
                None,
            )
            if reason is None
            else None
        )
        new_score = Fraction(new["buy_strength"]) if new is not None else None
        options = []
        for symbol, holding in sorted(account.holdings.items()):
            if symbol not in inputs.evidence:
                continue
            info = inputs.evidence[symbol]
            row = (
                ranked.get(symbol)
                if reason is None and not info.get("reason")
                else None
            )
            close = info.get("close")
            cost = positive(holding.get("average_cost"))
            floor_reason: AddOnReason | None = None
            if no_add_floor_pct is not None:
                # An account average can flag a breach but cannot clear the
                # daily-plan rule for every individual lot.
                floor_reason = "lot_cost_unproven"
                if (
                    cost is not None
                    and close is not None
                    and (
                        Fraction(close) * 100
                        <= Fraction(cost) * (100 + Fraction(no_add_floor_pct))
                    )
                ):
                    floor_reason = "at_or_below_no_add_floor"
            rejected = reason or info.get("reason") or floor_reason
            if rejected is None and row is None:
                rejected = "buy_not_ready"
            score = Fraction(row["buy_strength"]) if row is not None else None
            options.append((symbol, score, rejected, floor_reason))
        best_add = max(
            (
                (symbol, score)
                for symbol, score, rejected, _floor_reason in options
                if rejected is None and score is not None
            ),
            key=lambda option: option[1],
            default=None,
        )
        winner = "cash"
        if new_score is not None and new_score > CASH_SCORE:
            winner = "new_buy"
        if best_add is not None and best_add[1] > max(
            CASH_SCORE, new_score or CASH_SCORE
        ):
            winner = "add_on"
        comparison[ref] = {
            "winner": winner if reason is None else None,
            "reason": reason,
            "holdings_observed_at": account.observed_at.isoformat(),
            "new_buy_symbol": new["symbol"] if new is not None else None,
            "new_buy_score": str(new_score) if new_score is not None else None,
            "add_ons": {
                symbol: {
                    "score": str(score) if score is not None else None,
                    "no_add_floor_state": floor_reason or "not_applicable",
                    **(
                        {}
                        if winner == "add_on"
                        and best_add is not None
                        and symbol == best_add[0]
                        else {
                            "add_on": 0,
                            "reason": rejected
                            or {
                                "cash": "cash_higher_or_tied",
                                "new_buy": "new_buy_higher_or_tied",
                                "add_on": "another_add_on_higher",
                            }[winner],
                        }
                    ),
                }
                for symbol, score, rejected, floor_reason in options
            },
        }
    return {
        "cash_score": str(CASH_SCORE),
        "no_add_floor_pct": str(no_add_floor_pct)
        if no_add_floor_pct is not None
        else None,
        "no_add_floor_scope": "kr_only",
        "accounts": comparison,
    }

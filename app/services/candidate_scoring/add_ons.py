"""Read-only add-on evidence and account-level research comparison."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.account_value.report import account_total
from app.services.candidate_scoring.add_on_budget import (
    AccountCash,
    EntryLevels,
    PlanLoss,
    RiskCaps,
    decimal_text,
    size_add_on,
)
from app.services.candidate_scoring.arm_rules import COST_BPS
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.price_factors import Bar
from app.services.kr_decision_close import AUCTION_PROVISIONAL
from app.services.level_plans.trigger_rules import BUY_PRICE_METHOD, MAX_SLIPPAGE_BPS
from app.services.level_plans.vocabulary import (
    CRYPTO_STALE_AFTER_DAYS,
    EQUITY_STALE_AFTER_DAYS,
    live_batch_predicate,
)

if TYPE_CHECKING:
    from app.schemas.trading_policy import TradingPolicyDocument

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
    identity: str | None = None
    funding: Mapping[str, Any] | None = None


@dataclass
class AddOnInputs:
    accounts: dict[str, AccountHoldings] = field(default_factory=dict)
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    no_add_floor_pct: Decimal | None = None
    discovered_buys: set[str] = field(default_factory=set)
    market: Market | None = None
    cash: dict[str, AccountCash] = field(default_factory=dict)
    caps: dict[tuple[str, str], RiskCaps] = field(default_factory=dict)
    levels: dict[str, EntryLevels] = field(default_factory=dict)
    missing_stop: set[str] = field(default_factory=set)
    loss: dict[tuple[str, str], PlanLoss] = field(default_factory=dict)
    portfolios: dict[str, AccountExposure] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OpenOrder:
    symbol: str
    side: Literal["buy", "sell"]
    price: Decimal
    remaining: Decimal
    filled: Decimal

    @property
    def notional(self) -> Fraction:
        return Fraction(self.price) * Fraction(self.remaining)


@dataclass(frozen=True, slots=True)
class AccountExposure:
    symbols: dict[str, dict[str, str | None]]
    open_risk: dict[str, Fraction | None] | None

    def report(self, currency: str, proposed: Fraction) -> dict[str, Any]:
        risk = self.open_risk
        known = sum(
            (loss for loss in (risk or {}).values() if loss is not None), proposed
        )
        return {
            "quote_currency": currency,
            "symbol_exposure": self.symbols,
            "open_add_on_estimated_loss": (
                {symbol: decimal_text(loss) for symbol, loss in risk.items()}
                if risk is not None
                else None
            ),
            "aggregate_known_estimated_loss": decimal_text(known),
            "aggregate_estimated_loss": (
                decimal_text(known)
                if risk is not None and all(loss is not None for loss in risk.values())
                else None
            ),
        }


def _open_orders(funding: Mapping[str, Any]) -> list[OpenOrder] | None:
    raw = funding.get("open_orders")
    if not isinstance(raw, list):
        return None
    orders = []
    for row in raw:
        if not isinstance(row, dict):
            return None
        symbol, side = row.get("symbol"), row.get("side")
        price, remaining, filled = (
            positive(row.get("price")),
            positive(row.get("remaining")),
            finite_decimal(row.get("filled")),
        )
        if (
            not isinstance(symbol, str)
            or not symbol
            or side not in {"buy", "sell"}
            or price is None
            or remaining is None
            or filled is None
            or filled < 0
        ):
            return None
        orders.append(OpenOrder(symbol, side, price, remaining, filled))
    return orders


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

_BUY_ZONE = text(f"""
    SELECT DISTINCT ON (p.symbol) p.symbol, p.price_lower, p.price_upper,
           p.stop_price, p.invalidation_price, p.valid_until, p.state, p.price_method
    FROM public.level_plans p
    JOIN public.level_plan_batches b ON b.id = p.batch_id AND b.market = p.market
    WHERE p.market = :market AND p.symbol IN :symbols AND p.side = 'buy'
      AND p.account_type = 'live'
      AND b.cutoff_at < :cutoff AND p.data_cutoff < :cutoff
      AND b.observed_at < :cutoff AND {live_batch_predicate("b")}
      AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
               THEN pg_xact_commit_timestamp(p.xmin) < :cutoff ELSE false END
    ORDER BY p.symbol, b.observed_at DESC, p.plan_version DESC
""").bindparams(bindparam("symbols", expanding=True))

_ACCOUNT_VALUES = text("""
    SELECT DISTINCT ON (account) account, observed_at, cash, holdings, reasons, fx
    FROM review.account_value_snapshots
    WHERE account IN :accounts AND market = 'account'
      AND observed_at < :cutoff AND created_at < :cutoff
      AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
               THEN pg_xact_commit_timestamp(xmin) < :cutoff ELSE false END
    ORDER BY account, observed_at DESC, id DESC
""").bindparams(bindparam("accounts", expanding=True))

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
    funding = {
        ref: account.funding
        for ref, account in inputs.accounts.items()
        if account.complete
        and account.funding is not None
        and timedelta() <= cutoff - account.observed_at <= timedelta(minutes=15)
    }
    orders = {ref: _open_orders(item) for ref, item in funding.items()}
    held_or_ordered = set(bars)
    for listing in orders.values():
        held_or_ordered.update(order.symbol for order in listing or ())
    if market in _SECTOR and held_or_ordered:
        sectors = dict(
            (
                await db.execute(
                    _SECTOR[market], {**params, "symbols": sorted(held_or_ordered)}
                )
            )
            .tuples()
            .all()
        )
    from app.services.trading_policy_service import load_trading_policy

    policy = load_trading_policy()
    inputs.market = market
    if market == "kr":
        inputs.no_add_floor_pct = Decimal(str(policy.daily_plan.no_add_floor_pct))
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

    for zone in (await db.execute(_BUY_ZONE, params)).mappings():
        if (
            zone["state"] != "active"
            or zone["price_method"] not in {BUY_PRICE_METHOD, "limit_zone"}
            or not zone["valid_until"]
            or zone["valid_until"] <= cutoff
        ):
            continue
        first = positive(zone["price_upper"])
        support = positive(zone["price_lower"])
        stop = positive(zone["stop_price"])
        invalidation = positive(zone["invalidation_price"])
        symbol = zone["symbol"]
        if stop is None and invalidation is None:
            inputs.missing_stop.add(symbol)
            continue
        boundary = max(level for level in (stop, invalidation) if level is not None)
        price = prices.get(symbol)
        if price is None:
            continue
        if price.close <= boundary:
            evidence = inputs.evidence[symbol]
            evidence["reason"] = evidence["reason"] or "below_invalidation"
        elif first is not None and support is not None and boundary < support <= first:
            inputs.levels[symbol] = EntryLevels(first, support, stop or boundary)

    await _load_sizing_limits(
        db, market, cutoff, inputs, policy, prices, sectors, funding, orders
    )


async def _load_sizing_limits(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    inputs: AddOnInputs,
    policy: TradingPolicyDocument,
    prices: Mapping[str, Bar],
    sectors: Mapping[str, int],
    funding: Mapping[str, Mapping[str, Any]],
    orders: Mapping[str, list[OpenOrder] | None],
) -> None:
    identities = {
        account.identity: ref
        for ref, account in inputs.accounts.items()
        if account.identity is not None and account.complete and account.holdings
    }
    snapshots = (
        (
            await db.execute(
                _ACCOUNT_VALUES, {"accounts": sorted(identities), "cutoff": cutoff}
            )
        ).mappings()
        if identities
        else ()
    )
    currency = quote_currency(market)
    band = policy.thresholds.get(
        {
            "kr": "buy.per_symbol_notional_krw_range",
            "us": "buy.per_symbol_notional_usd_range",
        }.get(market, "")
    )
    band_max = (
        positive(band.value[1])
        if band and isinstance(band.value, list) and len(band.value) == 2
        else None
    )
    sector_limit = policy.thresholds.get("portfolio.sector_cluster_cap_pct")
    percent = positive(sector_limit.value) if sector_limit else None
    budget_pct = Fraction(str(policy.daily_plan.add_on_estimated_loss_budget_pct)) / 100
    values = {}
    for snapshot in snapshots:
        age = CRYPTO_STALE_AFTER_DAYS if market == "upbit" else EQUITY_STALE_AFTER_DAYS
        if cutoff - snapshot["observed_at"] > timedelta(days=age):
            continue
        value_krw = account_total(SimpleNamespace(**snapshot))
        rate = (
            Decimal(1)
            if currency == "KRW"
            else positive(snapshot["fx"].get("USD/KRW", {}).get("rate"))
        )
        if value_krw is not None and value_krw >= 0 and rate is not None:
            values[identities[snapshot["account"]]] = Fraction(value_krw) / Fraction(
                rate
            )

    for ref, account in inputs.accounts.items():
        listing = orders.get(ref)
        open_buys, open_sells = {}, {}
        loss_model = PlanLoss(cost_bps=COST_BPS[market], slippage_bps=MAX_SLIPPAGE_BPS)
        open_risk: dict[str, Fraction | None] = {}
        for order in listing or ():
            notionals = open_buys if order.side == "buy" else open_sells
            notionals[order.symbol] = (
                notionals.get(order.symbol, Fraction()) + order.notional
            )
            if order.side != "buy" or order.symbol not in account.holdings:
                continue
            # Existing orders lack a tranche ID. Reserve every held-symbol buy
            # against the symbol plan, including its confirmed partial fills.
            levels = inputs.levels.get(order.symbol)
            held_stop = positive(
                inputs.evidence.get(order.symbol, {}).get("stop_or_invalidation")
            )
            stop = levels.stop if levels else held_stop
            prior = open_risk.get(order.symbol, Fraction())
            open_risk[order.symbol] = (
                prior
                + loss_model.per_unit(order.price, stop)
                * (Fraction(order.remaining) + Fraction(order.filled))
                if stop is not None and prior is not None
                else None
            )

        fresh_holdings = account.complete and cutoff - account.observed_at <= timedelta(
            days=CRYPTO_STALE_AFTER_DAYS
            if market == "upbit"
            else EQUITY_STALE_AFTER_DAYS
        )
        holdings = (
            {
                symbol: Fraction(prices[symbol].close) * Fraction(item["quantity"])
                for symbol, item in account.holdings.items()
                if symbol in prices and positive(item.get("quantity")) is not None
            }
            if fresh_holdings
            else {}
        )
        exposures = {}
        for symbol in sorted(
            account.holdings.keys() | open_buys.keys() | open_sells.keys()
        ):
            marked = (
                holdings.get(symbol)
                if symbol in account.holdings
                else Fraction()
                if fresh_holdings
                else None
            )
            buys = open_buys.get(symbol, Fraction()) if listing is not None else None
            sells = open_sells.get(symbol, Fraction()) if listing is not None else None
            exposures[symbol] = {
                "holdings_notional": decimal_text(marked),
                "open_buy_notional": decimal_text(buys),
                "open_sell_notional": decimal_text(sells),
                "total_notional": decimal_text(
                    marked + buys if marked is not None and buys is not None else None
                ),
            }
        inputs.portfolios[ref] = AccountExposure(
            exposures, open_risk if listing is not None else None
        )
        cash = finite_decimal(funding.get(ref, {}).get("orderable_cash"))
        inputs.cash[ref] = AccountCash(
            cash if cash is not None and cash >= 0 else None,
            Decimal(decimal_text(sum(open_buys.values(), Fraction())) or "0")
            if listing is not None
            else None,
        )

        complete_sector = (
            listing is not None
            and holdings.keys() == account.holdings.keys()
            and holdings.keys() | open_buys.keys() <= sectors.keys()
        )
        sector_totals: dict[int, Fraction] = {}
        if complete_sector:
            for exposures_by_symbol in (holdings, open_buys):
                for symbol, value in exposures_by_symbol.items():
                    sector = sectors[symbol]
                    sector_totals[sector] = (
                        sector_totals.get(sector, Fraction()) + value
                    )
        value = values.get(ref)
        for symbol in account.holdings.keys() & inputs.evidence.keys():
            sector = sectors.get(symbol)
            inputs.caps[ref, symbol] = RiskCaps(
                max(
                    Fraction(),
                    Fraction(band_max) - holdings[symbol] - open_buys.get(symbol, 0),
                )
                if listing is not None and band_max is not None and symbol in holdings
                else None,
                max(
                    Fraction(),
                    value * Fraction(percent) / 100 - sector_totals.get(sector, 0),
                )
                if complete_sector
                and sector is not None
                and value is not None
                and percent is not None
                else None,
            )
            inputs.loss[ref, symbol] = PlanLoss(
                budget=value * budget_pct if value is not None else None,
                reserved=open_risk.get(symbol, Fraction())
                if listing is not None
                else None,
                cost_bps=loss_model.cost_bps,
                slippage_bps=loss_model.slippage_bps,
            )


def quote_currency(market: Market) -> str:
    return "USD" if market == "us" else "KRW"


def finite_decimal(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def positive(value: object) -> Decimal | None:
    number = finite_decimal(value)
    return number if number is not None and number > 0 else None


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
        outcomes = {}
        proposed = Fraction()
        for symbol, score, rejected, floor_reason in options:
            outcome = {
                "score": str(score) if score is not None else None,
                "no_add_floor_state": floor_reason or "not_applicable",
            }
            if winner == "add_on" and best_add is not None and symbol == best_add[0]:
                if inputs.market is not None:
                    sizing = size_add_on(
                        inputs.market,
                        inputs.cash.get(ref, AccountCash()),
                        inputs.caps.get((ref, symbol), RiskCaps()),
                        inputs.levels.get(symbol),
                        inputs.loss.get((ref, symbol), PlanLoss()),
                        basis_blocker=(
                            "stop_basis_unknown"
                            if symbol in inputs.missing_stop
                            else "entry_levels_unknown"
                        ),
                    )
                    outcome["sizing"] = sizing
                    proposed = Fraction(sizing["estimated_loss"])
                    if sizing["blockers"]:
                        outcome.update(add_on=0, reason=sizing["blockers"][0])
            else:
                outcome.update(
                    add_on=0,
                    reason=rejected
                    or {
                        "cash": "cash_higher_or_tied",
                        "new_buy": "new_buy_higher_or_tied",
                        "add_on": "another_add_on_higher",
                    }[winner],
                )
            outcomes[symbol] = outcome
        comparison[ref] = {
            "winner": winner if reason is None else None,
            "reason": reason,
            "holdings_observed_at": account.observed_at.isoformat(),
            "new_buy_symbol": new["symbol"] if new is not None else None,
            "new_buy_score": str(new_score) if new_score is not None else None,
            "add_ons": outcomes,
            **(
                {
                    "portfolio": inputs.portfolios[ref].report(
                        quote_currency(inputs.market), proposed
                    )
                }
                if inputs.market is not None and ref in inputs.portfolios
                else {}
            ),
        }
    return {
        "cash_score": str(CASH_SCORE),
        "no_add_floor_pct": str(no_add_floor_pct)
        if no_add_floor_pct is not None
        else None,
        "no_add_floor_scope": "kr_only",
        "accounts": comparison,
    }

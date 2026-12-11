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
from app.services.candidate_scoring.add_on_account import (
    WEIGHT_CAP_SOURCE,
    AccountState,
    BuyPlan,
    LossCut,
    StoredBook,
    build_add_on_plan,
)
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
from app.services.collection_usage import record_collection_reader_hits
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
    cash: Mapping[str, Any] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenOrderExposure:
    """Known order notionals and the estimated loss reserved for an add-on plan."""

    buy_notional: Fraction
    sell_notional: Fraction
    add_on_estimated_loss: Fraction | None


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
    stop_missing: set[str] = field(default_factory=set)
    loss_budgets: dict[str, Fraction] = field(default_factory=dict)
    # A missing account means unknown coverage. An empty mapping proves no orders.
    open_orders: dict[str, dict[str, OpenOrderExposure]] = field(default_factory=dict)
    # hk 8467, Upbit only: inputs of the stored add-on account labels.
    buy_plans: dict[str, BuyPlan] = field(default_factory=dict)
    plan_stops: dict[str, dict[str, Decimal]] = field(default_factory=dict)
    weight_cap_pct: Decimal | None = None
    books: dict[str, StoredBook] = field(default_factory=dict)
    loss_cuts: dict[str, LossCut] = field(default_factory=dict)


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
           p.stop_price, p.invalidation_price, p.valid_until, p.state, p.price_method,
           p.quantity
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

# Upbit only. The same 30-second stored-book window early detection uses.
_BOOK_MAX_AGE = timedelta(seconds=30)

_UPBIT_BOOKS = text("""
    SELECT requested.symbol, book.executable, book.reasons,
           book.best_bid, book.book_received_at
    FROM unnest(CAST(:symbols AS text[])) AS requested(symbol)
    CROSS JOIN LATERAL (
        SELECT r.executable, r.reasons, r.best_bid, r.book_received_at
        FROM public.upbit_exec_candidate_rows r
        JOIN public.upbit_exec_candidate_snapshots s ON s.id = r.snapshot_id
        WHERE r.market = requested.symbol
          AND r.book_received_at >= :floor AND r.book_received_at < :cutoff
          AND s.observed_at < :cutoff AND s.created_at < :cutoff
          AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
                   THEN pg_xact_commit_timestamp(r.xmin) < :cutoff ELSE false END
        ORDER BY r.book_received_at DESC, r.snapshot_id DESC
        LIMIT 1
    ) AS book
    WHERE current_setting('track_commit_timestamp') = 'on'
    ORDER BY requested.symbol
""")

_UPBIT_LOSS_CUTS = text("""
    SELECT DISTINCT ON (symbol) symbol, mode, session, stop_price, evaluated_at
    FROM review.mechanical_loss_cut_decisions
    WHERE account_mode = 'upbit' AND market = 'crypto' AND symbol IN :symbols
      AND evaluated_at < :cutoff AND created_at < :cutoff
      AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
               THEN pg_xact_commit_timestamp(xmin) < :cutoff ELSE false END
    ORDER BY symbol, session DESC, evaluated_at DESC, id DESC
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
        if market == "upbit" and stop is not None:
            inputs.plan_stops.setdefault(symbol, {})["level_plan_reduce"] = stop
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
        if market == "upbit":
            inputs.buy_plans[zone["symbol"]] = BuyPlan(
                first, positive(zone.get("quantity")), invalidation
            )
            bounds = [level for level in (stop, invalidation) if level is not None]
            if bounds:
                stops = inputs.plan_stops.setdefault(zone["symbol"], {})
                stops["level_plan_buy"] = max(bounds)
        if stop is None or invalidation is None:
            inputs.stop_missing.add(zone["symbol"])
            continue
        boundary = max(stop, invalidation)
        symbol = zone["symbol"]
        price = prices.get(symbol)
        if price is None:
            continue
        if price.close <= boundary:
            evidence = inputs.evidence[symbol]
            evidence["reason"] = evidence["reason"] or "below_invalidation"
        elif first is not None and support is not None and boundary < support <= first:
            inputs.levels[symbol] = EntryLevels(first, support, boundary)

    if market == "upbit":
        cap = policy.thresholds.get(WEIGHT_CAP_SOURCE)
        inputs.weight_cap_pct = positive(cap.value) if cap else None
        await _load_upbit_signals(db, cutoff, held, inputs)
    await _load_sizing_limits(db, market, cutoff, held, inputs, policy)


async def _load_upbit_signals(
    db: AsyncSession, cutoff: datetime, held: set[str], inputs: AddOnInputs
) -> None:
    """Stored books and recorded loss-cut decisions. No fill of any kind is read."""
    params = {"symbols": sorted(held), "cutoff": cutoff}
    books = await db.execute(_UPBIT_BOOKS, {**params, "floor": cutoff - _BOOK_MAX_AGE})
    for row in books.mappings():
        inputs.books[row["symbol"]] = StoredBook(
            bool(row["executable"]),
            tuple(row["reasons"]),
            positive(row["best_bid"]),
            row["book_received_at"],
        )
    for row in (await db.execute(_UPBIT_LOSS_CUTS, params)).mappings():
        inputs.loss_cuts[row["symbol"]] = LossCut(
            row["mode"], row["session"], row["stop_price"], row["evaluated_at"]
        )


def attach_add_on_plans(
    buy: Sequence[dict[str, Any]],
    sell: Sequence[Mapping[str, Any]],
    inputs: AddOnInputs,
    cutoff: datetime,
) -> None:
    """Store each Upbit add-on row's account effect, conflict and status (hk 8467)."""
    marks = {
        symbol: positive(evidence["close"])
        for symbol, evidence in inputs.evidence.items()
    }
    sells = {row["symbol"]: row for row in sell}
    for row in buy:
        if row.get("row_kind") != "add_on":
            continue
        symbol = row["symbol"]
        accounts = {}
        for ref in row["add_on_evidence"]["post_add_concentration"]:
            account = inputs.accounts[ref]
            accounts[ref] = AccountState(
                account.observed_at,
                {
                    key: Decimal(str(holding["quantity"]))
                    for key, holding in account.holdings.items()
                },
                account.cash,
                account.reasons,
            )
        row["add_on_plan"] = build_add_on_plan(
            symbol,
            cutoff,
            add_row=row,
            sell_row=sells.get(symbol),
            mark=Decimal(row["add_on_evidence"]["close"]),
            marks=marks,
            accounts=accounts,
            plan=inputs.buy_plans.get(symbol),
            stop_levels=inputs.plan_stops.get(symbol, {}),
            cap_pct=inputs.weight_cap_pct,
            book=inputs.books.get(symbol),
            loss_cut=inputs.loss_cuts.get(symbol),
        )


async def _load_sizing_limits(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    held: set[str],
    inputs: AddOnInputs,
    policy: TradingPolicyDocument,
) -> None:
    identities = {
        account.identity: ref
        for ref, account in inputs.accounts.items()
        if account.identity is not None
        and account.complete
        and held.intersection(account.holdings)
    }
    if not identities:
        return
    snapshots = (
        await db.execute(
            _ACCOUNT_VALUES, {"accounts": sorted(identities), "cutoff": cutoff}
        )
    ).mappings()
    await record_collection_reader_hits("account_value_snapshots", kind="strategy")
    currency = "USD" if market == "us" else "KRW"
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
        ref = identities[snapshot["account"]]
        age = CRYPTO_STALE_AFTER_DAYS if market == "upbit" else EQUITY_STALE_AFTER_DAYS
        if cutoff - snapshot["observed_at"] > timedelta(days=age):
            continue
        if not {
            "invalid_broker_balance",
            "duplicate_cash",
            "cash_duplicate_currency",
        }.intersection(snapshot["reasons"]):
            amount = snapshot["cash"].get(currency)
            cash = finite_decimal(amount)
            if cash is not None and cash < 0:
                cash = None
            # hk 8027/8061 proves reservations for kis_mock only. Scoring
            # accounts here are live and cannot borrow that reservation book.
            # Valuation cash also does not prove the amount available to order.
            inputs.cash[ref] = AccountCash(settled=cash)
        value_krw = account_total(SimpleNamespace(**snapshot))
        rate = (
            Decimal(1)
            if currency == "KRW"
            else positive(snapshot["fx"].get("USD/KRW", {}).get("rate"))
        )
        if value_krw is not None and value_krw >= 0 and rate is not None:
            values[ref] = Fraction(value_krw) / Fraction(rate)
            inputs.loss_budgets[ref] = values[ref] * budget_pct

    for symbol, evidence in inputs.evidence.items():
        for ref, exposure in evidence["post_add_concentration"].items():
            symbol_value = exposure["symbol_notional"]
            sector_value = exposure["sector_notional"]
            inputs.caps[ref, symbol] = RiskCaps(
                symbol_remaining=_remaining(Fraction(band_max), symbol_value)
                if band_max is not None and symbol_value is not None
                else None,
                sector_remaining=_remaining(
                    values[ref] * Fraction(percent) / 100, sector_value
                )
                if ref in values and percent is not None and sector_value is not None
                else None,
            )


def _remaining(limit: Fraction, exposure: str) -> Fraction:
    return max(Fraction(), limit - Fraction(exposure))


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


def _portfolio(
    inputs: AddOnInputs, ref: str, proposed_loss: Fraction, holdings_known: bool
) -> dict[str, Any]:
    account = inputs.accounts[ref]
    orders = inputs.open_orders.get(ref)
    exposures = {}
    for symbol in sorted(account.holdings.keys() | (orders or {}).keys()):
        marked = (
            inputs.evidence.get(symbol, {})
            .get("post_add_concentration", {})
            .get(ref, {})
            .get("symbol_notional")
        )
        holdings = (
            None
            if not holdings_known
            else Fraction(marked)
            if marked is not None
            else Fraction()
            if symbol not in account.holdings
            else None
        )
        order = (orders or {}).get(symbol)
        buys = (
            order.buy_notional if order else Fraction() if orders is not None else None
        )
        sells = (
            order.sell_notional if order else Fraction() if orders is not None else None
        )
        exposures[symbol] = {
            "holdings_notional": decimal_text(holdings),
            "open_buy_notional": decimal_text(buys),
            "open_sell_notional": decimal_text(sells),
            "total_notional": decimal_text(
                holdings + buys if holdings is not None and buys is not None else None
            ),
        }
    risks = {
        symbol: order.add_on_estimated_loss for symbol, order in (orders or {}).items()
    }
    known = proposed_loss + sum(
        (risk for risk in risks.values() if risk is not None), Fraction()
    )
    return {
        "quote_currency": "USD" if inputs.market == "us" else "KRW",
        "symbol_exposure": exposures,
        "open_add_on_estimated_loss": (
            {symbol: decimal_text(risk) for symbol, risk in risks.items()}
            if orders is not None
            else None
        ),
        "aggregate_known_estimated_loss": decimal_text(known),
        "aggregate_estimated_loss": (
            decimal_text(known)
            if orders is not None and all(risk is not None for risk in risks.values())
            else None
        ),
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
        proposed_loss = Fraction()
        for symbol, score, rejected, floor_reason in options:
            outcome = {
                "score": str(score) if score is not None else None,
                "no_add_floor_state": floor_reason or "not_applicable",
            }
            if winner == "add_on" and best_add is not None and symbol == best_add[0]:
                if inputs.market is not None:
                    orders = inputs.open_orders.get(ref)
                    order = (orders or {}).get(symbol)
                    reserved_loss = (
                        order.add_on_estimated_loss
                        if order
                        else Fraction()
                        if orders is not None
                        else None
                    )
                    sizing = size_add_on(
                        inputs.market,
                        inputs.cash.get(ref, AccountCash()),
                        inputs.caps.get((ref, symbol), RiskCaps()),
                        inputs.levels.get(symbol),
                        PlanLoss(
                            budget=inputs.loss_budgets.get(ref),
                            reserved=reserved_loss,
                            cost_bps=COST_BPS[inputs.market],
                            slippage_bps=MAX_SLIPPAGE_BPS,
                        ),
                        basis_blocker=(
                            "stop_basis_unknown"
                            if symbol in inputs.stop_missing
                            else "entry_levels_unknown"
                        ),
                    )
                    proposed_loss = Fraction(sizing["estimated_loss"])
                    outcome["sizing"] = sizing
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
                {"portfolio": _portfolio(inputs, ref, proposed_loss, reason is None)}
                if inputs.market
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

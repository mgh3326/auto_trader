"""Pure level-plan rules (hk 7464, ``level-plan-v1``).

Every number a plan carries is computed here from completed bars, the cutoff,
the budget and point-in-time non-price inputs. The module is pure: no clock, no
database, no network, no broker import. Prices and quantities are ``Decimal``;
a float input is a ``TypeError`` so a caller cannot silently lose precision.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from app.core.price_grid import SpotGrid
from app.core.upbit_tick import upbit_krw_tick
from app.services.level_plans.vocabulary import (
    ALWAYS_MOCK_MARKETS,
    ATR_PERIOD,
    BINANCE_MIN_NOTIONAL_USDT,
    CONSENSUS_UPSIDE_THRESHOLD_PCT,
    CRYPTO_QTY_STEP,
    CRYPTO_STALE_AFTER_DAYS,
    DEFAULT_BUDGET,
    ENTRY_ATR_FRACTION,
    EQUITY_MARKETS,
    EQUITY_STALE_AFTER_DAYS,
    FLOW_AGAINST_SIZE_MULTIPLIER,
    LIQUIDITY_CAP_FRACTION,
    LIQUIDITY_WINDOW_BARS,
    LOOKBACK_BARS,
    MAX_RISK_FRACTION_CRYPTO,
    MAX_RISK_FRACTION_EQUITY,
    MIN_HISTORY_BARS,
    MIN_TARGET_RETURN_CRYPTO,
    MIN_TARGET_RETURN_EQUITY,
    QUOTE_CURRENCY,
    REGISTRY_LIVE_MARKETS,
    SUPPORT_ATR_FALLBACK,
    SWING_SPAN,
    SYMBOL_PATTERN,
    TARGET_ATR_FALLBACK,
    UNCLASSIFIED_DISCLOSURE_SIZE_MULTIPLIER,
    UPBIT_KRW_MIN_ORDER_KRW,
)


@dataclass(frozen=True, slots=True)
class Bar:
    """One completed bar. ``time`` is the bar end in the venue's own clock."""

    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None
    close_basis: str | None = None
    #: The stored traded value of the bar in the market's quote currency, where
    #: the reader has one (hk 9124). ``None`` means unknown, not zero.
    value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class WatchlistBound:
    """The operator watchlist row (hk 7454) that governs this symbol, if any."""

    market: str
    symbol: str
    budget_krw: Decimal
    allowed_side: str  # buy | sell | both
    max_buy_price: Decimal | None = None
    min_sell_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class DailyPlanBound:
    """The effective published KR daily-plan rows for the same symbol.

    ``actionable`` is false when any effective row (candidate or holding) is
    not a buy/watch action; the prices are the conservative fold of every
    effective row.
    """

    version_seq: int
    actionable: bool
    max_buy_price: Decimal | None
    min_sell_price: Decimal | None
    valid_until: datetime | None
    actions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NonPriceInputs:
    """Point-in-time non-price evidence. Unknown is ``None``, never zero."""

    foreign_net_5s: Decimal | None = None
    disclosures_recent: int | None = None
    consensus_upside_pct: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PlanRequest:
    market: str
    symbol: str
    bars: tuple[Bar, ...]
    cutoff: datetime
    observed_at: datetime
    #: Expiry resolved by the caller's calendar; ``None`` means it could not be.
    expires_at: datetime | None = None
    watchlist: WatchlistBound | None = None
    #: Budget already converted into the market's quote currency (``None`` when
    #: a KRW watchlist budget could not be converted).
    budget: Decimal | None = None
    fx_note: str | None = None
    daily_plan: DailyPlanBound | None = None
    non_price: NonPriceInputs = field(default_factory=NonPriceInputs)
    mock_unlisted: bool = False
    halted: bool = False
    #: ``False`` when the symbol is not NXT eligible (kr_nxt plans only).
    nxt_eligible: bool = True
    #: The scoring run's exclusion reason when the run left this symbol off its
    #: buy board and no sell-board row holds it (hk 8005). Such a symbol is never
    #: a buy plan; it is recorded as ``watch``.
    scoring_excluded: str | None = None
    #: hk 8354: the plan's strategy (``level_plan.<rule version>``) is ``live`` for
    #: this market in the registry, read at build time. ``False`` is the default, so
    #: a caller that does not read the registry plans a mock level.
    strategy_live: bool = False
    spot_grid: SpotGrid | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    market: str
    symbol: str
    state: str  # active | watch
    reason_code: str | None
    rationale_codes: tuple[str, ...]
    quote_currency: str
    buy_limit_price: Decimal | None
    buy_max_price: Decimal | None
    quantity: Decimal | None
    notional: Decimal | None
    sell_target_price: Decimal | None
    stop_price: Decimal | None
    invalidation_price: Decimal | None
    valid_until: datetime | None
    budget: Decimal
    budget_source: str
    data_cutoff: datetime
    last_bar_at: datetime | None
    mock_only: bool
    atr: Decimal | None
    support_price: Decimal | None
    resistance_price: Decimal | None
    reason_detail: str | None = None
    #: The v2 fields a writer stores for this plan, when the producer already fixed
    #: them (a held symbol's reduce or hold row, hk 8024). ``None``: the buy mapping.
    v2: Any | None = None
    #: hk 9124: the liquidity cap applied to a buy row's size (``None`` for rows
    #: that are not capped: reduce rows, mock-only Binance rows, refusals before
    #: the size step).
    liquidity: LiquidityCap | None = None


@dataclass(frozen=True, slots=True)
class LiquidityCap:
    """The liquidity cap of one buy row and what it did (hk 9124).

    ``state`` is ``known`` when 20 completed bars all had a traded value, else
    ``unknown`` with a closed ``reason``: an unknown cap never binds and is
    recorded as such (missing is not zero). ``basis`` says where the 20 values
    came from: the stored bar value, ``close x volume``, or a mix of the two.
    """

    state: str  # known | unknown
    reason: str | None
    basis: str | None
    median_value: Decimal | None
    cap_value: Decimal | None
    cap_quantity: Decimal | None
    budget_quantity: Decimal | None
    bound: bool

    def as_record(self) -> dict[str, Any]:
        def dec(value: Decimal | None) -> str | None:
            return None if value is None else str(value)

        return {
            "window_bars": LIQUIDITY_WINDOW_BARS,
            "fraction": str(LIQUIDITY_CAP_FRACTION),
            "state": self.state,
            "reason": self.reason,
            "basis": self.basis,
            "median_traded_value": dec(self.median_value),
            "cap_value": dec(self.cap_value),
            "cap_quantity": dec(self.cap_quantity),
            "budget_quantity": dec(self.budget_quantity),
            "bound": self.bound,
        }


def _traded_value(bar: Bar) -> tuple[Decimal, str] | None:
    """The bar's traded value and its basis, or ``None`` when it is unknown."""
    if bar.value is not None:
        value, basis = bar.value, "stored_value"
    elif bar.volume is not None:
        value, basis = bar.close * bar.volume, "close_x_volume"
    else:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value, basis


def _median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def liquidity_cap(
    market: str,
    bars: tuple[Bar, ...],
    buy_limit: Decimal,
    budget_quantity: Decimal,
    grid: SpotGrid | None,
) -> LiquidityCap:
    """1% of the median traded value of the last 20 completed bars, in quantity.

    The quantity is floored to the market unit (whole shares; the crypto step or
    the Binance grid). With fewer than 20 bars, or a bar whose value is unknown,
    nothing is capped and the result says why.
    """
    window = bars[-LIQUIDITY_WINDOW_BARS:]
    if len(window) < LIQUIDITY_WINDOW_BARS:
        return LiquidityCap(
            "unknown",
            "insufficient_bars",
            None,
            None,
            None,
            None,
            budget_quantity,
            False,
        )
    resolved = [_traded_value(bar) for bar in window]
    if any(item is None for item in resolved):
        return LiquidityCap(
            "unknown", "missing_value", None, None, None, None, budget_quantity, False
        )
    known = [item for item in resolved if item is not None]
    bases = {basis for _, basis in known}
    basis = bases.pop() if len(bases) == 1 else "mixed"
    median_value = _median([value for value, _ in known])
    cap_value = median_value * LIQUIDITY_CAP_FRACTION
    raw = cap_value / buy_limit
    if market in EQUITY_MARKETS:
        cap_quantity = raw.to_integral_value(rounding=ROUND_FLOOR)
    else:
        cap_quantity = crypto_quantity(raw, grid)
    return LiquidityCap(
        "known",
        None,
        basis,
        median_value,
        cap_value,
        cap_quantity,
        budget_quantity,
        cap_quantity < budget_quantity,
    )


def _tick(market: str, price: Decimal) -> Decimal:
    """Venue price increment at ``price``.

    KR equities use the KRX tick table (``app.mcp_server.tick_size``, the single
    implementation), Upbit uses its own KRW table, US equities trade in cents
    (0.0001 below one dollar) and Binance prices are quantised to six
    significant digits — conservative for the executor, which applies the
    exact symbol filter.
    """
    if market in ("kr", "kr_nxt"):
        from app.mcp_server.tick_size import get_tick_size_kr

        return Decimal(get_tick_size_kr(float(price)))
    if market == "upbit":
        return upbit_krw_tick(price)
    if market in ("us", "us_day"):
        return Decimal("0.01") if price >= 1 else Decimal("0.0001")
    if market == "binance":
        exponent = price.adjusted() - 5
        tick = Decimal(1).scaleb(exponent)
        return tick if tick > 0 else Decimal("1e-8")
    raise ValueError(f"unknown market {market!r}")


def _project(value: Decimal, step: Decimal, origin: Decimal, rounding: str) -> Decimal:
    if step == 0:
        return value
    return (
        origin + ((value - origin) / step).to_integral_value(rounding=rounding) * step
    )


def floor_tick(market: str, price: Decimal, *, grid: SpotGrid | None = None) -> Decimal:
    if grid is not None:
        return _project(price, grid.tick, grid.min_price, ROUND_FLOOR)
    return _project(price, _tick(market, price), Decimal(0), ROUND_FLOOR)


def ceil_tick(market: str, price: Decimal, *, grid: SpotGrid | None = None) -> Decimal:
    if grid is not None:
        return _project(
            max(price, grid.min_price), grid.tick, grid.min_price, ROUND_CEILING
        )
    return _project(price, _tick(market, price), Decimal(0), ROUND_CEILING)


def crypto_quantity(raw: Decimal, grid: SpotGrid | None) -> Decimal:
    if grid is None:
        return raw.quantize(CRYPTO_QTY_STEP, rounding=ROUND_FLOOR)
    if raw < grid.min_qty:
        return Decimal(0)
    return _project(raw, grid.step, grid.min_qty, ROUND_FLOOR)


def true_ranges(bars: tuple[Bar, ...]) -> list[Decimal]:
    ranges: list[Decimal] = []
    previous_close: Decimal | None = None
    for bar in bars:
        if bar.high < bar.low:
            raise ValueError("invalid_bar_range")
        span = bar.high - bar.low
        if previous_close is not None:
            span = max(
                span, abs(bar.high - previous_close), abs(bar.low - previous_close)
            )
        ranges.append(span)
        previous_close = bar.close
    return ranges


def atr(bars: tuple[Bar, ...], period: int = ATR_PERIOD) -> Decimal | None:
    """Simple average of the last ``period`` true ranges (``level-plan-v1``)."""
    if len(bars) < period + 1:
        return None
    ranges = true_ranges(bars)[-(period):]
    return sum(ranges, Decimal(0)) / Decimal(period)


def swing_lows(bars: tuple[Bar, ...], span: int = SWING_SPAN) -> list[Decimal]:
    levels: list[Decimal] = []
    for index in range(span, len(bars) - span):
        window = bars[index - span : index + span + 1]
        low = bars[index].low
        if low == min(bar.low for bar in window) and low < min(
            bar.low for i, bar in enumerate(window) if i != span
        ):
            levels.append(low)
    return levels


def swing_highs(bars: tuple[Bar, ...], span: int = SWING_SPAN) -> list[Decimal]:
    levels: list[Decimal] = []
    for index in range(span, len(bars) - span):
        window = bars[index - span : index + span + 1]
        high = bars[index].high
        if high == max(bar.high for bar in window) and high > max(
            bar.high for i, bar in enumerate(window) if i != span
        ):
            levels.append(high)
    return levels


def _mock_only(request: PlanRequest) -> bool:
    """A plan without an operator watchlist row is never live-eligible.

    The producer marks unlisted symbols, but the rule is enforced here too so a
    direct caller cannot publish a live level for an operator-unselected symbol.
    ``binance`` has no live path at all. hk 8354: a US regular plan additionally
    needs its plan strategy ``live`` for the US market in the registry — the
    producer passes that answer (``strategy_live``) and an unreadable registry is
    ``False``, so the plan is a mock level, never a guess.
    """
    return (
        request.watchlist is None
        or request.mock_unlisted
        or request.market in ALWAYS_MOCK_MARKETS
        or (request.market in REGISTRY_LIVE_MARKETS and not request.strategy_live)
    )


def _watch(
    request: PlanRequest,
    reason: str,
    *,
    rationale: tuple[str, ...] = (),
    budget: Decimal | None = None,
    budget_source: str = "default",
    detail: str | None = None,
    atr_value: Decimal | None = None,
    support: Decimal | None = None,
    resistance: Decimal | None = None,
    liquidity: LiquidityCap | None = None,
) -> Plan:
    last = request.bars[-1].time if request.bars else None
    until = request.expires_at
    if until is not None and until <= request.cutoff:
        # A watch row never carries an expiry the database would refuse.
        until = None
    return Plan(
        market=request.market,
        symbol=request.symbol,
        state="watch",
        reason_code=reason,
        rationale_codes=tuple(dict.fromkeys((*rationale, reason))),
        quote_currency=QUOTE_CURRENCY[request.market],
        buy_limit_price=None,
        buy_max_price=None,
        quantity=None,
        notional=None,
        sell_target_price=None,
        stop_price=None,
        invalidation_price=None,
        valid_until=until,
        budget=budget if budget is not None else DEFAULT_BUDGET[request.market],
        budget_source=budget_source,
        data_cutoff=request.cutoff,
        last_bar_at=last,
        mock_only=_mock_only(request),
        atr=atr_value,
        support_price=support,
        resistance_price=resistance,
        reason_detail=detail,
        liquidity=liquidity,
    )


def failed_plan(request: PlanRequest) -> Plan:
    """The ``watch`` row for a symbol whose plan computation raised.

    The producer calls this for one symbol only, so a single symbol's failure
    never aborts its market batch. The reason is the closed
    ``plan_computation_failed``; the exception class is logged by the caller, never
    stored, and no number is carried over from the failed computation.
    """
    return _watch(request, "plan_computation_failed")


def build_plan(request: PlanRequest) -> Plan:
    """Compute one plan. A refusal is a ``watch`` row with a closed reason."""
    market = request.market
    if market not in DEFAULT_BUDGET:
        raise ValueError(f"unknown market {market!r}")
    if not re.fullmatch(SYMBOL_PATTERN[market], request.symbol):
        raise ValueError("invalid_symbol")
    if request.cutoff.utcoffset() is None or request.observed_at.utcoffset() is None:
        raise ValueError("naive_timestamp")
    if request.watchlist is not None and request.watchlist.budget_krw <= 0:
        raise ValueError("invalid_budget")

    if request.scoring_excluded is not None:
        return _watch(request, "scoring_run_excluded", detail=request.scoring_excluded)
    if market == "kr_nxt" and not request.nxt_eligible:
        return _watch(request, "symbol_not_nxt_eligible")
    if request.halted:
        return _watch(request, "halted_suspect")
    if request.expires_at is None:
        return _watch(request, "calendar_unknown")
    if request.expires_at <= request.cutoff:
        return _watch(request, "expiry_passed")

    bars = tuple(bar for bar in request.bars if bar.time <= request.cutoff)
    if len(bars) < MIN_HISTORY_BARS:
        return _watch(request, "insufficient_history")

    stale_days = (
        EQUITY_STALE_AFTER_DAYS if market in EQUITY_MARKETS else CRYPTO_STALE_AFTER_DAYS
    )
    if (request.cutoff - bars[-1].time).days > stale_days:
        return _watch(request, "stale_bars")

    close = bars[-1].close
    if close <= 0:
        return _watch(request, "price_missing")

    window = bars[-LOOKBACK_BARS:]
    atr_value = atr(window)
    if atr_value is None or atr_value <= 0:
        return _watch(request, "insufficient_history")

    rationale: list[str] = []

    # ---- buy zone -------------------------------------------------------
    limit_pre = close - ENTRY_ATR_FRACTION * atr_value
    lows = [level for level in swing_lows(window) if level < close]
    if lows:
        support = max(lows)
        rationale.append("swing_support")
    else:
        support = close - SUPPORT_ATR_FALLBACK * atr_value
        rationale.append("atr_support_fallback")
    if support <= 0:
        return _watch(request, "price_missing")
    limit_pre = min(limit_pre, support + atr_value / 4)
    if limit_pre <= 0:
        # ``atr`` is an absolute range and can exceed the price after a deep fall;
        # a zone at or below zero has no venue tick, so it is refused before
        # ``floor_tick`` (which raises on a non-positive price).
        return _watch(
            request, "zone_empty", rationale=tuple(rationale), atr_value=atr_value
        )
    buy_limit = floor_tick(market, limit_pre, grid=request.spot_grid)
    buy_max = floor_tick(market, close, grid=request.spot_grid)
    if buy_limit <= 0 or buy_limit >= buy_max:
        return _watch(
            request, "zone_empty", rationale=tuple(rationale), atr_value=atr_value
        )

    # ---- target ---------------------------------------------------------
    highs = [level for level in swing_highs(window) if level > buy_limit]
    if highs:
        resistance = min(highs)
        rationale.append("swing_resistance")
    else:
        recent_high = max(bar.high for bar in window[-20:])
        if recent_high > buy_limit:
            resistance = recent_high
            rationale.append("recent_range_target")
        else:
            resistance = close + TARGET_ATR_FALLBACK * atr_value
            rationale.append("atr_target_fallback")
    sell_target = ceil_tick(
        market, max(resistance, close + atr_value), grid=request.spot_grid
    )
    min_return = (
        MIN_TARGET_RETURN_EQUITY
        if market in EQUITY_MARKETS
        else MIN_TARGET_RETURN_CRYPTO
    )
    if sell_target < buy_limit * (1 + min_return):
        return _watch(
            request,
            "target_too_close",
            rationale=tuple(rationale),
            atr_value=atr_value,
            support=support,
            resistance=resistance,
        )

    # ---- stop and invalidation -----------------------------------------
    # The raw levels are checked before a tick is placed. ``atr`` is an absolute,
    # gap-inclusive range: after a deep fall it can exceed the buy limit or the
    # support, and then the stop (or invalidation) would sit at or below zero,
    # that is a risk larger than the whole price. Such a level has no tick, so the
    # plan is refused as ``risk_too_wide`` instead of raising in ``floor_tick``.
    raw_stop = min(support - atr_value / 2, buy_limit - atr_value)
    raw_invalidation = support - atr_value
    if raw_stop <= 0 or raw_invalidation <= 0:
        return _watch(
            request,
            "risk_too_wide",
            rationale=tuple(rationale),
            atr_value=atr_value,
            support=support,
            resistance=resistance,
        )
    stop = floor_tick(market, raw_stop, grid=request.spot_grid)
    invalidation = floor_tick(market, raw_invalidation, grid=request.spot_grid)
    rationale.append("atr_stop")
    rationale.append("support_invalidation")
    min_price = request.spot_grid.min_price if request.spot_grid else Decimal(0)
    if (
        stop <= 0
        or invalidation <= 0
        or stop >= buy_limit
        or min(stop, invalidation) < min_price
    ):
        return _watch(
            request,
            "risk_too_wide",
            rationale=tuple(rationale),
            atr_value=atr_value,
            support=support,
            resistance=resistance,
        )
    max_risk = (
        MAX_RISK_FRACTION_EQUITY
        if market in EQUITY_MARKETS
        else MAX_RISK_FRACTION_CRYPTO
    )
    if (buy_limit - stop) / buy_limit > max_risk:
        return _watch(
            request,
            "risk_too_wide",
            rationale=tuple(rationale),
            atr_value=atr_value,
            support=support,
            resistance=resistance,
        )

    # ---- budget and non-price inputs ------------------------------------
    budget: Decimal
    budget_source: str
    if request.watchlist is not None:
        budget = request.budget
        if budget is None and QUOTE_CURRENCY[market] == "KRW":
            budget = request.watchlist.budget_krw
        if budget is None or budget <= 0:
            return _watch(
                request,
                "fx_unavailable",
                rationale=tuple(rationale),
                atr_value=atr_value,
                support=support,
                resistance=resistance,
            )
        budget_source = "watchlist"
        rationale.append("budget_watchlist")
        if request.watchlist.allowed_side == "sell":
            return _watch(
                request,
                "watchlist_side_sell_only",
                rationale=tuple(rationale),
                budget=budget,
                budget_source=budget_source,
                atr_value=atr_value,
                support=support,
                resistance=resistance,
            )
        if request.watchlist.max_buy_price is not None:
            rationale.append("watchlist_bounds_applied")
            capped = floor_tick(
                market,
                min(buy_max, request.watchlist.max_buy_price),
                grid=request.spot_grid,
            )
            if capped < buy_max:
                rationale.append("watchlist_max_buy_clamped")
                buy_max = capped
            if buy_max <= 0 or buy_limit >= buy_max:
                return _watch(
                    request,
                    "watchlist_max_buy_below_zone",
                    rationale=tuple(rationale),
                    budget=budget,
                    budget_source=budget_source,
                    atr_value=atr_value,
                    support=support,
                    resistance=resistance,
                )
        if request.watchlist.min_sell_price is not None:
            raised = ceil_tick(
                market, request.watchlist.min_sell_price, grid=request.spot_grid
            )
            if raised > sell_target:
                rationale.append("watchlist_min_sell_raised")
                sell_target = raised
    else:
        budget = (
            request.budget if request.budget is not None else DEFAULT_BUDGET[market]
        )
        budget_source = "default"
        rationale.append("budget_default")

    if request.fx_note:
        rationale.append(request.fx_note)

    multiplier = Decimal(1)
    np_inputs = request.non_price
    if np_inputs.foreign_net_5s is not None:
        if np_inputs.foreign_net_5s > 0:
            rationale.append("flow_supportive")
        elif np_inputs.foreign_net_5s < 0:
            rationale.append("flow_against")
            multiplier *= FLOW_AGAINST_SIZE_MULTIPLIER
    if np_inputs.disclosures_recent is not None and np_inputs.disclosures_recent > 0:
        rationale.append("disclosure_recent_unclassified")
        multiplier *= UNCLASSIFIED_DISCLOSURE_SIZE_MULTIPLIER
    if (
        np_inputs.consensus_upside_pct is not None
        and np_inputs.consensus_upside_pct >= CONSENSUS_UPSIDE_THRESHOLD_PCT
    ):
        rationale.append("consensus_upside")
    effective_budget = budget * multiplier

    # ---- daily-plan bounds (KR) -----------------------------------------
    if request.daily_plan is not None:
        bound = request.daily_plan
        if not bound.actionable:
            return _watch(
                request,
                "daily_plan_row_not_actionable",
                rationale=tuple(rationale),
                budget=effective_budget,
                budget_source=budget_source,
                atr_value=atr_value,
                support=support,
                resistance=resistance,
            )
        rationale.append("daily_plan_bounds_applied")
        if bound.max_buy_price is not None:
            capped = floor_tick(
                market, min(buy_max, bound.max_buy_price), grid=request.spot_grid
            )
            if capped < buy_max:
                rationale.append("daily_plan_max_buy_clamped")
                buy_max = capped
            if buy_max <= 0 or buy_limit >= buy_max:
                return _watch(
                    request,
                    "watchlist_max_buy_below_zone",
                    rationale=tuple(rationale),
                    budget=effective_budget,
                    budget_source=budget_source,
                    atr_value=atr_value,
                    support=support,
                    resistance=resistance,
                )
        if bound.min_sell_price is not None:
            sell_target = max(
                sell_target,
                ceil_tick(market, bound.min_sell_price, grid=request.spot_grid),
            )
        if bound.valid_until is not None:
            request = _replace_expiry(
                request, min(request.expires_at, bound.valid_until)
            )
            if request.expires_at <= request.cutoff:
                return _watch(
                    request,
                    "expiry_passed",
                    rationale=tuple(rationale),
                    budget=effective_budget,
                    budget_source=budget_source,
                    atr_value=atr_value,
                    support=support,
                    resistance=resistance,
                )

    # ---- size -----------------------------------------------------------
    size_kwargs: dict[str, Any] = {
        "rationale": tuple(rationale),
        "budget": effective_budget,
        "budget_source": budget_source,
        "atr_value": atr_value,
        "support": support,
        "resistance": resistance,
    }
    if market in EQUITY_MARKETS:
        quantity = (effective_budget / buy_limit).to_integral_value(
            rounding=ROUND_FLOOR
        )
        if quantity < 1:
            return _watch(request, "budget_below_one_share", **size_kwargs)
    else:
        quantity = crypto_quantity(effective_budget / buy_limit, request.spot_grid)
        if quantity <= 0:
            return _watch(request, "budget_below_min_notional", **size_kwargs)
        notional = quantity * buy_limit
        floor = (
            UPBIT_KRW_MIN_ORDER_KRW if market == "upbit" else BINANCE_MIN_NOTIONAL_USDT
        )
        if notional < floor:
            return _watch(request, "budget_below_min_notional", **size_kwargs)

    # ---- liquidity cap (hk 9124) ----------------------------------------
    # Buy rows only; a mock-only venue (Binance) is left as it was.
    liquidity: LiquidityCap | None = None
    if market not in ALWAYS_MOCK_MARKETS:
        liquidity = liquidity_cap(market, bars, buy_limit, quantity, request.spot_grid)
        if liquidity.state == "unknown":
            rationale.append("liquidity_unknown")
        elif liquidity.bound:
            assert liquidity.cap_quantity is not None
            rationale.append("liquidity_capped")
            quantity = liquidity.cap_quantity
            size_kwargs["rationale"] = tuple(rationale)
            below_minimum = quantity < 1 if market in EQUITY_MARKETS else quantity <= 0
            if not below_minimum and market not in EQUITY_MARKETS:
                floor = (
                    UPBIT_KRW_MIN_ORDER_KRW
                    if market == "upbit"
                    else BINANCE_MIN_NOTIONAL_USDT
                )
                below_minimum = quantity * buy_limit < floor
            if below_minimum:
                return _watch(request, "illiquid", liquidity=liquidity, **size_kwargs)

    notional = quantity * buy_limit
    if request.watchlist is None or request.mock_unlisted:
        rationale.append("mock_unlisted_candidate")
    if request.market in ALWAYS_MOCK_MARKETS or (
        request.market in REGISTRY_LIVE_MARKETS and not request.strategy_live
    ):
        rationale.append("mock_venue")

    return Plan(
        market=market,
        symbol=request.symbol,
        state="active",
        reason_code=None,
        rationale_codes=tuple(dict.fromkeys(rationale)),
        quote_currency=QUOTE_CURRENCY[market],
        buy_limit_price=buy_limit,
        buy_max_price=buy_max,
        quantity=quantity,
        notional=notional,
        sell_target_price=sell_target,
        stop_price=stop,
        invalidation_price=invalidation,
        valid_until=request.expires_at,
        budget=effective_budget,
        budget_source=budget_source,
        data_cutoff=request.cutoff,
        last_bar_at=bars[-1].time,
        mock_only=_mock_only(request),
        atr=atr_value,
        support_price=support,
        resistance_price=resistance,
        liquidity=liquidity,
    )


def _replace_expiry(request: PlanRequest, expires_at: datetime) -> PlanRequest:
    return PlanRequest(
        market=request.market,
        symbol=request.symbol,
        bars=request.bars,
        cutoff=request.cutoff,
        observed_at=request.observed_at,
        expires_at=expires_at,
        watchlist=request.watchlist,
        budget=request.budget,
        fx_note=request.fx_note,
        daily_plan=request.daily_plan,
        non_price=request.non_price,
        mock_unlisted=request.mock_unlisted,
        halted=request.halted,
        nxt_eligible=request.nxt_eligible,
        spot_grid=request.spot_grid,
    )


__all__ = [
    "Bar",
    "DailyPlanBound",
    "LiquidityCap",
    "NonPriceInputs",
    "Plan",
    "PlanRequest",
    "WatchlistBound",
    "atr",
    "build_plan",
    "failed_plan",
    "liquidity_cap",
    "ceil_tick",
    "floor_tick",
    "swing_highs",
    "swing_lows",
    "true_ranges",
]

"""Level-plan producer: candidates → levels → an append-only batch (hk 7464).

The producer reads stored price history and point-in-time evidence, computes a
plan per candidate with :mod:`app.services.level_plans.rules`, and hands the
batch to the store. It never sends an order, never calls a broker account
surface, and performs no writes of its own.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import readers, scoring
from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    NonPriceInputs,
    Plan,
    PlanRequest,
    WatchlistBound,
    build_plan,
)
from app.services.level_plans.vocabulary import (
    QUOTE_CURRENCY,
    RULES_VERSION,
    SYMBOL_PATTERN,
)

logger = logging.getLogger(__name__)

#: Batch warning for each run holdings state that is not a usable read. A
#: confirmed empty read is a fact and carries none; it is in ``params`` only.
HOLDINGS_WARNINGS = {
    "read_failed": "holdings_read_failed",
    "unavailable": "holdings_unavailable",
    "unconfirmed": "holdings_unconfirmed",
}

#: Mock-venue universe used when no watchlist row names a symbol. Public market
#: data only; every plan here is ``mock_only``.
BINANCE_UNIVERSE: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")

__all__ = [
    "BINANCE_UNIVERSE",
    "MarketPlans",
    "build_all",
    "build_market",
    "canonical_inputs",
]


def canonical_inputs(payload: dict) -> str:
    """Canonical JSON of a plan's inputs, for the stored ``input_sha256``."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(payload: dict) -> str:
    return hashlib.sha256(canonical_inputs(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MarketPlans:
    market: str
    observed_at: datetime
    cutoff_at: datetime
    session_date: date
    rules_version: str
    params: dict
    watchlist_state: str
    warnings: tuple[str, ...]
    plans: tuple[Plan, ...]
    inputs: dict[str, dict] = field(default_factory=dict)


async def _fx_for(
    market: str, watchlist: dict[str, WatchlistBound] | None, now: datetime
) -> tuple[tuple[Decimal, str, datetime] | None, list[str]]:
    """FX only when a watchlist budget in KRW must become the quote currency."""
    if watchlist is None or QUOTE_CURRENCY[market] == "KRW":
        return None, []
    quote = await readers.exchange_rate(now)
    if quote is None:
        return None, ["fx_unavailable"]
    return quote, []


def _utcnow() -> datetime:
    """Wall clock; tests replace it to pin the public-read cutoff."""
    return datetime.now(UTC)


async def _binance_inputs(
    symbols: Sequence[str],
) -> tuple[dict[str, tuple[Bar, ...]], datetime, datetime, list[str]]:
    """Public daily klines, the cutoff they prove and the fetch completion.

    ``cut`` is the instant the read began: only klines that had already closed
    by then are kept, so the plan's ``data_cutoff`` never follows the bar it
    uses and no bar that closed during the fetch enters the plan.
    """
    from app.services.brokers.binance.public_daily import fetch_daily_klines

    cut = _utcnow()
    klines, observed_at, errors = await fetch_daily_klines(list(symbols))
    warnings = ["bar_source_errors"] if errors else []
    for symbol, kind in sorted(errors.items()):
        logger.warning("level_plans binance %s failed: %s", symbol, kind)
    bars = {
        symbol: tuple(
            Bar(
                time=kline.open_time,
                open=kline.open,
                high=kline.high,
                low=kline.low,
                close=kline.close,
                volume=kline.volume,
            )
            for kline in series
            if kline.close_time <= cut
        )
        for symbol, series in klines.items()
    }
    return bars, cut, observed_at, warnings


async def build_market(
    db: AsyncSession,
    market: str,
    *,
    top_n: int,
    now: datetime | None = None,
    configured_symbols: Sequence[str] = (),
    scoring_run: scoring.ScoringRun | None = None,
) -> MarketPlans:
    """Build one market's batch. Raises ``CalendarUnavailable`` on a calendar gap.

    With ``scoring_run`` the candidates come from that run's boards (hk 7906);
    without it they come from the watchlist and the screener, unchanged.
    """
    observed_now = now or datetime.now(UTC)
    cutoff_at = observed_now
    session = await readers.session_date_for(market, cutoff_at)
    try:
        expires_at: datetime | None = await readers.valid_until_for(
            market, session, cutoff_at
        )
    except readers.CalendarUnavailable:
        expires_at = None

    watchlist = await readers.watchlist_bounds(db, market)
    warnings: list[str] = []
    if watchlist is None:
        warnings.append("registry_absent")

    configured = tuple(configured_symbols) or (
        BINANCE_UNIVERSE if market == "binance" else ()
    )
    selection: scoring.Selection | None = None
    if scoring_run is None:
        candidates = await readers.candidates_for(
            db,
            market,
            limit=top_n,
            session_date=session,
            cutoff=cutoff_at,
            watchlist=watchlist,
            configured=configured,
        )
    else:
        # A scoring build takes its candidates from the run's boards only: the
        # watchlist first (its bounds still apply), then ranked buys, then the
        # held symbols of the sell board. ``kr_nxt`` can only trade symbols the
        # universe marks NXT-eligible, so the run is filtered to those.
        eligible: set[str] | None = None
        if market == "kr_nxt":
            pool = {
                pick.symbol for picks in scoring_run.boards.values() for pick in picks
            }
            pool.update(watchlist or ())
            eligible = await readers.nxt_eligible_symbols(db, sorted(pool))
        selection = scoring.select(
            scoring_run,
            watchlist=tuple(watchlist or ()),
            limit=top_n,
            eligible=eligible,
        )
        candidates = list(selection.symbols)
        if configured and market != "binance":
            # A scoring build takes its candidates from the run only; an
            # explicit --symbols list is recorded but not used.
            warnings.append("declared_symbols_ignored")
        if not candidates:
            warnings.append("scoring_run_no_candidates")
        # A failed holdings read is reported apart from confirmed zero holdings:
        # the sell board is empty either way, but only one of them is a fact.
        holdings = scoring.holdings_state(scoring_run)
        if holdings in HOLDINGS_WARNINGS:
            warnings.append(HOLDINGS_WARNINGS[holdings])
    # A candidate whose symbol cannot be stored is skipped and counted, so one
    # malformed screener row never fails the whole market batch.
    symbols = [s for s in candidates if re.fullmatch(SYMBOL_PATTERN[market], s)]
    if len(symbols) != len(candidates):
        warnings.append("invalid_symbols_skipped")
    return await _assemble(
        db,
        market=market,
        symbols=symbols,
        session=session,
        cutoff_at=cutoff_at,
        observed_at=observed_now,
        expires_at=expires_at,
        watchlist=watchlist,
        warnings=warnings,
        top_n=top_n,
        configured=configured,
        scoring_run=scoring_run,
        picks=selection.picks if selection is not None else {},
        excluded=selection.excluded if selection is not None else {},
        held_excluded=selection.held_excluded if selection is not None else {},
    )


async def _assemble(
    db: AsyncSession,
    *,
    market: str,
    symbols: Sequence[str],
    session: date,
    cutoff_at: datetime,
    observed_at: datetime,
    expires_at: datetime | None,
    watchlist: dict[str, WatchlistBound] | None,
    warnings: list[str],
    top_n: int,
    configured: Sequence[str],
    scoring_run: scoring.ScoringRun | None = None,
    picks: dict[str, scoring.ScoringPick] | None = None,
    excluded: dict[str, str] | None = None,
    held_excluded: dict[str, str] | None = None,
) -> MarketPlans:
    extra_warnings = list(warnings)
    picks = picks or {}
    excluded = excluded or {}
    held_excluded = held_excluded or {}

    if market == "binance":
        bars, cutoff_at, source_observed_at, binance_warnings = await _binance_inputs(
            symbols
        )
        observed_at = max(observed_at, source_observed_at)
        extra_warnings.extend(binance_warnings)
        halted: set[str] = set()
    else:
        bars = await readers.bars_for(db, market, symbols, cutoff=cutoff_at)
        halted = (
            await readers.halted_symbols(db, symbols)
            if market in ("kr", "kr_nxt")
            else set()
        )

    closes = {
        symbol: series[-1].close
        for symbol, series in bars.items()
        if series and series[-1].close > 0
    }
    non_price = await readers.non_price_inputs(
        db,
        market,
        symbols,
        cutoff=cutoff_at,
        session_date=session,
        closes=closes,
    )
    daily_bounds: dict[str, DailyPlanBound] = {}
    if market in ("kr", "kr_nxt"):
        daily_bounds = await readers.daily_plan_bounds(db, session, symbols)

    fx, fx_warnings = await _fx_for(market, watchlist, observed_at)
    extra_warnings.extend(fx_warnings)

    nxt_eligible = await _nxt_eligibility(db, market, symbols)

    plans: list[Plan] = []
    inputs: dict[str, dict] = {}
    for symbol in symbols:
        series = bars.get(symbol, ())
        bound = watchlist.get(symbol) if watchlist else None
        budget: Decimal | None = None
        fx_note: str | None = None
        if bound is not None:
            if QUOTE_CURRENCY[market] == "KRW":
                budget = bound.budget_krw
            elif fx is not None:
                budget = bound.budget_krw / fx[0]
                fx_note = "fx_converted_budget"
                extra_warnings.append("fx_converted_budget")
        request = PlanRequest(
            market=market,
            symbol=symbol,
            bars=series,
            cutoff=cutoff_at,
            observed_at=observed_at,
            expires_at=expires_at,
            watchlist=bound,
            budget=budget,
            fx_note=fx_note,
            daily_plan=daily_bounds.get(symbol),
            non_price=non_price.get(symbol, NonPriceInputs()),
            # Only a symbol the operator listed is live-eligible; without a
            # registry row (or without the registry at all) the plan is a mock
            # level, never a live one.
            mock_unlisted=bound is None,
            halted=symbol in halted,
            nxt_eligible=symbol in nxt_eligible,
            scoring_excluded=excluded.get(symbol),
        )
        plan = build_plan(request)
        plans.append(plan)
        inputs[symbol] = _input_record(
            market=market,
            plan=plan,
            bars=series,
            bound=bound,
            daily_bound=request.daily_plan,
            non_price=request.non_price,
            fx=fx,
            cutoff=cutoff_at,
            scoring_run=scoring_run,
            pick=picks.get(symbol),
            buy_exclusion=excluded.get(symbol) or held_excluded.get(symbol),
            buy_excluded=symbol in excluded,
        )

    return MarketPlans(
        market=market,
        observed_at=observed_at,
        cutoff_at=cutoff_at,
        session_date=session,
        rules_version=RULES_VERSION,
        params={
            "top_n": top_n,
            "watchlist_state": "absent" if watchlist is None else "present",
            "declared_symbols": list(configured),
            **(
                {
                    "scoring_run_id": scoring_run.run_id,
                    "holdings_state": scoring.holdings_state(scoring_run),
                }
                if scoring_run is not None
                else {}
            ),
        },
        watchlist_state="absent" if watchlist is None else "present",
        warnings=tuple(dict.fromkeys(extra_warnings)),
        plans=tuple(plans),
        inputs=inputs,
    )


async def _nxt_eligibility(
    db: AsyncSession, market: str, symbols: Sequence[str]
) -> set[str]:
    if market != "kr_nxt" or not symbols:
        return set(symbols)
    return await readers.nxt_eligible_symbols(db, symbols)


def _input_record(
    *,
    market: str,
    plan: Plan,
    bars: Sequence[Bar],
    bound: WatchlistBound | None,
    daily_bound: DailyPlanBound | None,
    non_price: NonPriceInputs,
    fx: tuple[Decimal, str, datetime] | None,
    cutoff: datetime,
    scoring_run: scoring.ScoringRun | None = None,
    pick: scoring.ScoringPick | None = None,
    buy_exclusion: str | None = None,
    buy_excluded: bool = False,
) -> dict:
    def dec(value: Decimal | None) -> str | None:
        return None if value is None else str(value)

    def at(value: datetime | None) -> str | None:
        return None if value is None else value.isoformat()

    return {
        "cutoff": at(cutoff),
        "bars": {
            "count": len(bars),
            "first_at": at(bars[0].time) if bars else None,
            "last_at": at(bars[-1].time) if bars else None,
            "last_close": dec(bars[-1].close) if bars else None,
            **(
                {"close_basis": bars[-1].close_basis}
                if bars and bars[-1].close_basis
                else {}
            ),
        },
        "structure": {
            "atr": dec(plan.atr),
            "support": dec(plan.support_price),
            "resistance": dec(plan.resistance_price),
        },
        "budget": {"value": dec(plan.budget), "source": plan.budget_source},
        "watchlist": None
        if bound is None
        else {
            "market": bound.market,
            "symbol": bound.symbol,
            "budget_krw": str(bound.budget_krw),
            "allowed_side": bound.allowed_side,
            "max_buy_price": dec(bound.max_buy_price),
            "min_sell_price": dec(bound.min_sell_price),
        },
        "daily_plan": None
        if daily_bound is None
        else {
            "version_seq": daily_bound.version_seq,
            "actionable": daily_bound.actionable,
            "actions": list(daily_bound.actions),
            "max_buy_price": dec(daily_bound.max_buy_price),
            "min_sell_price": dec(daily_bound.min_sell_price),
            "valid_until": at(daily_bound.valid_until),
        },
        "non_price": {
            "foreign_net_5s": dec(non_price.foreign_net_5s),
            "disclosures_recent": non_price.disclosures_recent,
            "consensus_upside_pct": dec(non_price.consensus_upside_pct),
        },
        "fx": None
        if fx is None
        else {"usd_krw": str(fx[0]), "source": fx[1], "observed_at": at(fx[2])},
        "market": market,
        # The scoring board row this plan was built from, when the build named
        # a run. The read API finds derived plans by ``scoring_run_id``.
        **(
            {
                "scoring_run_id": scoring_run.run_id,
                "scoring_board": pick.board,
                "scoring_rank": pick.rank,
                "scoring_score": pick.score,
            }
            if scoring_run is not None and pick is not None
            else {}
        ),
        # hk 8005: the run left this symbol off its buy board. ``outcome`` says
        # whether that stopped the plan (no sell-board row holds it: ``watch``) or
        # the symbol is held and keeps its reduce plan (``reduce``).
        **(
            {
                "scoring_buy_exclusion": {
                    "scoring_run_id": scoring_run.run_id,
                    "reason": buy_exclusion,
                    "outcome": "watch" if buy_excluded else "reduce",
                }
            }
            if scoring_run is not None and buy_exclusion is not None
            else {}
        ),
    }


async def build_all(
    db: AsyncSession,
    markets: Sequence[str],
    *,
    top_n: int,
    now: datetime | None = None,
    configured_symbols: Sequence[str] = (),
) -> tuple[list[MarketPlans], dict[str, str]]:
    """Build every requested market; a market failure is reported, not hidden."""
    observed = now or datetime.now(UTC)
    batches: list[MarketPlans] = []
    failures: dict[str, str] = {}
    for market in markets:
        try:
            batches.append(
                await build_market(
                    db,
                    market,
                    top_n=top_n,
                    now=observed,
                    configured_symbols=configured_symbols,
                )
            )
        except readers.CalendarUnavailable as exc:
            failures[market] = f"calendar_unavailable:{exc}"
        except Exception as exc:  # noqa: BLE001 - one market must not hide others
            logger.warning(
                "level_plans market %s failed: %s", market, type(exc).__name__
            )
            failures[market] = type(exc).__name__
    return batches, failures


def input_sha256(inputs: dict) -> str:
    return _sha256(inputs)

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import load_policy
from app.services.level_plans import held as held_rules
from app.services.level_plans import mock_account as mock_rules
from app.services.level_plans import readers, scoring, trigger_rules
from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    NonPriceInputs,
    Plan,
    PlanRequest,
    WatchlistBound,
    _watch,
    build_plan,
    failed_plan,
)
from app.services.level_plans.vocabulary import (
    QUOTE_CURRENCY,
    REGISTRY_LIVE_MARKETS,
    RULES_VERSION,
    SYMBOL_PATTERN,
    THESIS_STATES,
    WATCHLIST_MARKET,
    plan_strategy,
)

logger = logging.getLogger(__name__)

#: Batch warning for each run holdings state that is not a usable read. A
#: confirmed empty read is a fact and carries none; it is in ``params`` only.
BINANCE_POSITIONS_READ_FAILED = "binance_demo_positions_read_failed"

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
    "HeldInputs",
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
class HeldInputs:
    """What a build knows about the symbols of a run's sell board (hk 8024).

    ``positions`` is unusable when the run's holdings state is not a confirmed
    read; the sell-board symbols are then skipped with its ``reason`` and never
    planned. ``reservations`` and ``theses`` only matter once positions are usable.
    """

    positions: scoring.HeldPositions
    reservations: readers.SellReservations
    theses: Mapping[str, str]
    sell_symbols: frozenset[str]
    exit_price_ceilings: Mapping[str, Decimal | None] = field(default_factory=dict)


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

    @property
    def publication_block_reason(self) -> str | None:
        if self.market == "binance" and BINANCE_POSITIONS_READ_FAILED in self.warnings:
            return BINANCE_POSITIONS_READ_FAILED
        return None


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
    long_term_theses: Mapping[str, str] | None = None,
    mock_account: mock_rules.MockAccount | None = None,
) -> MarketPlans:
    """Build one market's batch. Raises ``CalendarUnavailable`` on a calendar gap.

    With ``scoring_run`` the candidates come from that run's boards (hk 7906);
    without it they come from the watchlist and the screener. A symbol
    of the run's sell board is a held position: it gets a reduce, hold or watch row
    from :mod:`app.services.level_plans.held`, or none when the run's holdings read
    is not a confirmed one (hk 8024). Upbit buy-only watchlist rows declare
    accumulation when a holdings snapshot confirms the position (hk 8497).
    ``long_term_theses`` maps symbols the operator declared long-term to their
    thesis state.
    """
    theses = _checked_theses(long_term_theses)
    if mock_account is not None:
        # hk 8051: the kis_mock plan set. Everything below is the live path.
        return await _build_mock_market(
            db,
            market,
            top_n=top_n,
            now=now,
            scoring_run=scoring_run,
            theses=theses,
            mock_account=mock_account,
        )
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

    configured = tuple(configured_symbols)
    candidate_sources: dict[str, tuple[str, ...]] = {}
    selection: scoring.Selection | None = None
    held_inputs: HeldInputs | None = None
    declared = {
        symbol
        for symbol, bound in (watchlist or {}).items()
        if market == "upbit" and bound.allowed_side == "buy"
    }
    accumulation: set[str] = set()
    if scoring_run is None:
        if market == "binance":
            from app.services.brokers.binance.public_daily import (
                fetch_usdt_spot_candidates,
            )

            candidate_sources = {}
            candidates = []

            def add_candidate(symbol: str, source: str) -> None:
                if symbol not in candidate_sources:
                    candidates.append(symbol)
                    candidate_sources[symbol] = (source,)
                elif source not in candidate_sources[symbol]:
                    candidate_sources[symbol] = (*candidate_sources[symbol], source)

            for symbol in configured:
                add_candidate(symbol.strip().upper(), "configured")
            for symbol in sorted(watchlist or {}):
                add_candidate(symbol, "operator_watchlist")
            try:
                ranked = await fetch_usdt_spot_candidates(top_n)
            except Exception as exc:  # noqa: BLE001 - batch records safe fallback
                logger.warning(
                    "level_plans binance universe read failed: %s", type(exc).__name__
                )
                warnings.append("binance_universe_read_failed")
                for symbol in BINANCE_UNIVERSE:
                    add_candidate(symbol, "fallback_fixed_universe")
            else:
                for row in ranked:
                    add_candidate(row.symbol, "demo_24h_quote_volume")
        else:
            candidates = await readers.candidates_for(
                db,
                market,
                limit=top_n,
                session_date=session,
                cutoff=cutoff_at,
                watchlist=watchlist,
                configured=configured,
            )
        selected = declared.intersection(candidates)
        if selected:
            accumulation = await _screener_accumulation(
                db, cutoff_at, selected, warnings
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
        held_inputs = await _held_inputs(
            db,
            market,
            scoring_run,
            selection,
            cutoff_at,
            theses,
            read_for_accumulation=bool(declared.intersection(candidates)),
        )
        if held_inputs.positions.usable:
            accumulation = {
                symbol
                for symbol in declared
                if held_inputs.positions.quantities.get(symbol, Decimal(0)) > 0
            }
        if held_inputs.sell_symbols and not held_inputs.positions.usable:
            # No reduce row without a confirmed holdings read, and no empty list
            # either: the sell-board symbols are left out and the batch says why.
            candidates = [s for s in candidates if s not in held_inputs.sell_symbols]
            warnings.append("held_reduce_skipped")
    if market == "binance":
        try:
            positions = await readers.binance_demo_positions(db)
        except Exception as exc:  # noqa: BLE001 - optional ledger read
            logger.warning(
                "level_plans Binance demo positions failed: %s", type(exc).__name__
            )
            warnings.append(BINANCE_POSITIONS_READ_FAILED)
            held_inputs = None
        else:
            quantities = {
                symbol: position.residual for symbol, position in positions.items()
            }
            held_inputs = HeldInputs(
                scoring.HeldPositions(True, None, quantities),
                readers.SellReservations(True, None),
                theses,
                frozenset(quantities),
                {
                    symbol: position.exit_price_ceiling
                    for symbol, position in positions.items()
                },
            )
            candidates.extend(sorted(quantities.keys() - set(candidates)))
            for symbol in quantities:
                candidate_sources[symbol] = (
                    *candidate_sources.get(symbol, ()),
                    "binance_demo_e1_position",
                )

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
        held=held_inputs,
        accumulation=accumulation,
        candidate_sources=candidate_sources,
    )


async def _build_mock_market(
    db: AsyncSession,
    market: str,
    *,
    top_n: int,
    now: datetime | None,
    scoring_run: scoring.ScoringRun | None,
    theses: Mapping[str, str],
    mock_account: mock_rules.MockAccount,
) -> MarketPlans:
    """The kis_mock plan set (hk 8051): buy rows and held rows for the mock account.

    Candidates are the run's ranked buys plus every symbol the mock account holds;
    the run's own sell board (the live accounts' holdings) is not used. Every row is
    ``account_type`` mock under the unchanged buy (hk 8003) and held (hk 8024)
    rules, bound to the same scoring run id. A failed or unproven mock holdings read
    leaves the held symbols out with its reason, never as "no holdings". Symbols the
    operator watchlist lists for live are left out and named in the params: a mock
    row for one of them would advance the live plan's version.
    """
    if market not in mock_rules.SUPPORTED_MARKETS:
        raise ValueError("mock_account_market_unsupported")
    if scoring_run is None:
        raise ValueError("mock_account_requires_scoring_run")
    observed_now = now or datetime.now(UTC)
    cutoff_at = observed_now
    session = await readers.session_date_for(market, cutoff_at)
    try:
        expires_at: datetime | None = await readers.valid_until_for(
            market, session, cutoff_at
        )
    except readers.CalendarUnavailable:
        expires_at = None

    live_listed = set(await readers.watchlist_bounds(db, market) or {})
    warnings: list[str] = ["mock_account_watchlist_not_applicable"]

    positions = mock_account.positions
    held_symbols = (
        frozenset(s for s, qty in positions.quantities.items() if qty > 0)
        if positions.usable
        else frozenset()
    )
    # The run's sell board is the live accounts' holdings: only its buy board feeds
    # a mock build.
    buy_only = replace(scoring_run, boards={**scoring_run.boards, "sell": ()})
    selection = scoring.select(buy_only, limit=top_n)
    picks = dict(selection.picks)
    candidates = list(selection.symbols)
    unranked = {
        pick.symbol: pick.unranked_reason
        for pick in scoring_run.boards.get("buy", ())
        if pick.rank is None
    }
    for symbol in sorted(held_symbols):
        if symbol not in candidates:
            candidates.append(symbol)
        if symbol not in picks:
            for board in scoring.BOARDS:
                found = next(
                    (
                        p
                        for p in scoring_run.boards.get(board, ())
                        if p.symbol == symbol
                    ),
                    None,
                )
                if found is not None:
                    picks[symbol] = found
                    break
    skipped_live = sorted(s for s in candidates if s in live_listed)
    if skipped_live:
        candidates = [s for s in candidates if s not in live_listed]
        held_symbols = held_symbols - live_listed
        warnings.append("mock_account_live_listed_skipped")
    if not positions.usable:
        warnings.append("mock_holdings_unavailable")
        warnings.append("held_reduce_skipped")
    if not candidates:
        warnings.append("scoring_run_no_candidates")
    symbols = [s for s in candidates if re.fullmatch(SYMBOL_PATTERN[market], s)]
    if len(symbols) != len(candidates):
        warnings.append("invalid_symbols_skipped")

    reservations = (
        await readers.sell_reservations(db, market, cutoff_at, kis_mock_only=True)
        if held_symbols
        else readers.SellReservations(False, "not_read")
    )
    held = HeldInputs(positions, reservations, theses, frozenset(held_symbols))
    record = {
        **mock_account.record,
        "scoring_run_id": scoring_run.run_id,
        "live_listed_skipped": skipped_live,
    }
    return await _assemble(
        db,
        market=market,
        symbols=symbols,
        session=session,
        cutoff_at=cutoff_at,
        observed_at=observed_now,
        expires_at=expires_at,
        watchlist=None,
        warnings=warnings,
        top_n=top_n,
        configured=(),
        scoring_run=scoring_run,
        picks=picks,
        excluded={},
        held_excluded={s: unranked[s] for s in held_symbols if s in unranked},
        held=held,
        mock_record=record,
    )


def _checked_theses(theses: Mapping[str, str] | None) -> dict[str, str]:
    """Operator-declared long-term thesis states, refused unless closed words."""
    checked: dict[str, str] = {}
    for symbol, state in (theses or {}).items():
        if state not in THESIS_STATES:
            raise ValueError(f"invalid_thesis_state:{symbol}")
        checked[symbol] = state
    return checked


async def _held_inputs(
    db: AsyncSession,
    market: str,
    run: scoring.ScoringRun,
    selection: scoring.Selection,
    cutoff: datetime,
    theses: Mapping[str, str],
    *,
    read_for_accumulation: bool,
) -> HeldInputs:
    sell_symbols = frozenset(
        symbol for symbol, pick in selection.picks.items() if pick.board == "sell"
    )
    if not sell_symbols and not read_for_accumulation:
        return HeldInputs(
            scoring.HeldPositions(False, "no_sell_board_symbols"),
            readers.SellReservations(False, "not_read"),
            theses,
            sell_symbols,
        )
    state = scoring.holdings_state(run)
    if state not in ("ok", "confirmed_empty"):
        return HeldInputs(
            scoring.HeldPositions(False, f"holdings_{state}"),
            readers.SellReservations(False, "not_read"),
            theses,
            sell_symbols,
        )
    try:
        accounts = await readers.held_accounts(db, run.market, run.cutoff_at)
        positions = scoring.resolve_held(run, accounts)
    except Exception as exc:  # noqa: BLE001 - a failed read is reported, never "none"
        logger.warning("level_plans held positions failed: %s", type(exc).__name__)
        positions = scoring.HeldPositions(False, "holdings_snapshot_unread")
    if not positions.usable or not sell_symbols:
        reservations = readers.SellReservations(False, "not_read")
    else:
        reservations = await readers.sell_reservations(db, market, cutoff)
    return HeldInputs(positions, reservations, theses, sell_symbols)


async def _screener_accumulation(
    db: AsyncSession, cutoff: datetime, declared: set[str], warnings: list[str]
) -> set[str]:
    """Identify declared coins held in a complete, fresh Upbit snapshot."""
    try:
        max_age = timedelta(days=load_policy().holdings_stale_after_days)
        accounts = await readers.held_accounts(db, "upbit", cutoff)
    except Exception as exc:  # noqa: BLE001 - preserve the ordinary screener build
        logger.warning("level_plans held positions failed: %s", type(exc).__name__)
        warnings.append("holdings_read_failed")
        return set()
    return {
        symbol
        for account in accounts
        if account.complete and cutoff - max_age <= account.observed_at <= cutoff
        for symbol in declared.intersection(account.quantities)
        if account.quantities[symbol] > 0
    }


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
    held: HeldInputs | None = None,
    accumulation: set[str] | None = None,
    candidate_sources: Mapping[str, tuple[str, ...]] | None = None,
    mock_record: dict | None = None,
) -> MarketPlans:
    extra_warnings = list(warnings)
    picks = picks or {}
    excluded = excluded or {}
    held_excluded = held_excluded or {}

    grids = {}
    if market == "binance":
        from app.services.brokers.binance.public_daily import fetch_spot_grids

        bars, cutoff_at, source_observed_at, binance_warnings = await _binance_inputs(
            symbols
        )
        observed_at = max(observed_at, source_observed_at)
        extra_warnings.extend(binance_warnings)
        try:
            grids = await fetch_spot_grids(symbols)
        except Exception as exc:  # noqa: BLE001 - missing grids produce watch rows
            logger.warning(
                "level_plans Binance exchangeInfo failed: %s", type(exc).__name__
            )
        if any(symbol not in grids for symbol in symbols):
            extra_warnings.append("binance_exchange_info_unavailable")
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
    # hk 8354: the plan strategy is ``level_plan.<rule version>``, so whether a
    # symbol's plan may be live follows the registry once, for the whole batch.
    live = await _strategy_live(db, market)

    plans: list[Plan] = []
    inputs: dict[str, dict] = {}
    failed_symbols: list[str] = []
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
        accumulating = accumulation is not None and symbol in accumulation
        held_for_reduce = (
            held
            if held is not None and symbol in held.sell_symbols and not accumulating
            else None
        )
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
            scoring_excluded=None if accumulating else excluded.get(symbol),
            strategy_live=live,
            spot_grid=grids.get(symbol),
        )
        held_record: dict | None = None
        try:
            if market == "binance" and request.spot_grid is None:
                if held_for_reduce is None:
                    plan = _watch(
                        request,
                        "price_missing",
                        detail="binance_exchange_info_unavailable",
                    )
                else:
                    held_plan = held_rules.exchange_info_unavailable(
                        request, _held_context(held_for_reduce, symbol, session)
                    )
                    plan, held_record = held_plan.plan, held_plan.record
            elif held_for_reduce is not None:
                held_plan = held_rules.plan_held(
                    request, _held_context(held_for_reduce, symbol, session)
                )
                plan, held_record = held_plan.plan, held_plan.record
            else:
                plan = build_plan(request)
        except Exception as exc:  # noqa: BLE001 - one symbol must not abort the batch
            # Pure rule code only: the reads above are done, so this catches a
            # rule computation that raised. The symbol becomes a watch row with a
            # closed reason; the other symbols of the batch are still built.
            logger.warning(
                "level_plans symbol %s failed: %s", symbol, type(exc).__name__
            )
            failed_symbols.append(symbol)
            extra_warnings.append("plan_computation_failed")
            if held_for_reduce is not None:
                held_plan = held_rules.failed_plan(request)
                plan, held_record = held_plan.plan, held_plan.record
            else:
                plan = failed_plan(request)
        if accumulating:
            plan = replace(
                plan, rationale_codes=(*plan.rationale_codes, "operator_accumulation")
            )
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
            accumulating=accumulating,
            held_record=held_record,
            mock_record=mock_record,
            candidate_sources=(candidate_sources or {}).get(symbol, ()),
        )

    params = {
        "top_n": top_n,
        "watchlist_state": "absent" if watchlist is None else "present",
        "declared_symbols": list(configured),
        **(
            {
                "scoring_run_id": scoring_run.run_id,
                "holdings_state": (
                    mock_record["holdings_state"]
                    if mock_record is not None
                    else scoring.holdings_state(scoring_run)
                ),
                "held": (
                    _mock_unread_params(held)
                    if mock_record is not None
                    and held is not None
                    and not held.positions.usable
                    else _held_params(held, plans, symbols)
                ),
            }
            if scoring_run is not None
            else {}
        ),
        **(
            {"held": _held_params(held, plans, symbols)}
            if market == "binance" and held is not None
            else {}
        ),
        **({"account": "kis_mock", "mock_account": mock_record} if mock_record else {}),
    }
    if failed_symbols:
        params["plan_computation_failures"] = {
            "reason": "plan_computation_failed",
            "symbols": sorted(failed_symbols),
        }

    return MarketPlans(
        market=market,
        observed_at=observed_at,
        cutoff_at=cutoff_at,
        session_date=session,
        rules_version=RULES_VERSION,
        params=params,
        watchlist_state="absent" if watchlist is None else "present",
        warnings=tuple(dict.fromkeys(extra_warnings)),
        plans=tuple(plans),
        inputs=inputs,
    )


def _held_context(
    held: HeldInputs, symbol: str, session: date
) -> held_rules.HeldContext:
    quantity = held.positions.quantities.get(symbol) if held.positions.usable else None
    reserved = (
        held.reservations.by_symbol.get(symbol, Decimal(0))
        if held.reservations.known
        else None
    )
    return held_rules.HeldContext(
        held_quantity=quantity,
        account_quantities=held.positions.by_account.get(symbol, ()),
        reserved_quantity=reserved,
        reservation_reason=held.reservations.reason,
        thesis_state=held.theses.get(symbol),
        exit_price_ceiling=held.exit_price_ceilings.get(symbol),
        session_date=session,
    )


def _mock_unread_params(held: HeldInputs) -> dict:
    """A mock build whose holdings were not read: no rows, and the reason why."""
    return {
        "sell_symbols": 0,
        "rows": 0,
        "skipped_reason": held.positions.reason,
        "skipped_symbols": [],
    }


def _held_params(
    held: HeldInputs | None, plans: Sequence[Plan], symbols: Sequence[str]
) -> dict:
    """The batch's account of its held positions: rows made, or why none were."""
    if held is None or not held.sell_symbols:
        return {"sell_symbols": 0}
    if not held.positions.usable:
        return {
            "sell_symbols": len(held.sell_symbols),
            "rows": 0,
            "skipped_reason": held.positions.reason,
            "skipped_symbols": sorted(held.sell_symbols),
        }
    made = [
        plan
        for plan in plans
        if plan.symbol in held.sell_symbols and plan.v2 is not None
    ]
    return {
        "sell_symbols": len(held.sell_symbols),
        "reduce_rows": sum(
            1
            for plan in made
            if plan.v2 is not None
            and plan.v2.side == "reduce"
            and plan.state == "active"
        ),
        "hold_rows": sum(1 for plan in made if plan.reason_code == "long_horizon_hold"),
        "watch_rows": sum(
            1
            for plan in made
            if plan.state == "watch" and plan.reason_code != "long_horizon_hold"
        ),
        "reservation_state": "known" if held.reservations.known else "unknown",
        "reservation_reason": held.reservations.reason,
    }


async def _strategy_live(db: AsyncSession, market: str) -> bool:
    """Whether this market's plan strategy is ``live`` in the registry (hk 8354).

    🔴 The registry id is the **plan row's** rule version, not the batch's: the
    store writes ``trigger_rules.RULE_VERSION`` into every buy, reduce and hold
    plan row (``v2.derive_*``) and the E1 issuer reads exactly
    ``level_plan.<row.rule_version>`` from that row. The batch's
    ``vocabulary.RULES_VERSION`` is a different id and is deliberately never
    asked: promoting only it would mark rows live that the issuer refuses
    ``strategy_not_live``, while promoting the row's id is what lets issuance
    follow.

    A market the registry cannot name, an absent view or a read failure is
    ``False``: the plans are mock levels, which is the safe direction.
    """
    if market not in REGISTRY_LIVE_MARKETS:
        return False
    live = await readers.live_strategy_ids(db, WATCHLIST_MARKET[market])
    return plan_strategy(trigger_rules.RULE_VERSION) in live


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
    accumulating: bool = False,
    held_record: dict | None = None,
    mock_record: dict | None = None,
    candidate_sources: Sequence[str] = (),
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
        # hk 9124: the liquidity cap of a buy row, whether it bound and its basis.
        # Absent for rows that are not capped, so those rows' hashes do not move.
        **(
            {"liquidity": plan.liquidity.as_record()}
            if plan.liquidity is not None
            else {}
        ),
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
        **({"candidate_sources": list(candidate_sources)} if candidate_sources else {}),
        # hk 8024: a held symbol's basis, quantity and thesis (reduce/hold/watch).
        **({"held": held_record} if held_record is not None else {}),
        # hk 8051: the mock account's plan set. Every row names the account and
        # the run it is bound to, ranked or not.
        **(
            {
                "account": "kis_mock",
                "scoring_run_id": mock_record["scoring_run_id"],
                "mock_holdings_basis": mock_record["holdings_basis"],
            }
            if mock_record is not None
            else {}
        ),
        # The scoring board row this plan was built from, when the build named
        # a run. The read API finds derived plans by ``scoring_run_id``.
        **(
            {
                "scoring_run_id": scoring_run.run_id,
                "scoring_board": pick.board,
                "scoring_rank": pick.rank,
                "scoring_score": pick.score,
                # hk 8079: which buy row the plan took. Absent for a row a run
                # stored before the key existed.
                **({"scoring_row_kind": pick.row_kind} if pick.row_kind else {}),
            }
            if scoring_run is not None and pick is not None
            else {}
        ),
        **(
            {
                "accumulation": {
                    "declared_by": "operator_watchlist",
                    "scoring_buy_exclusion": buy_exclusion,
                }
            }
            if accumulating
            else {}
        ),
        # hk 8005: preserve the run's reason and how the plan handled it.
        **(
            {
                "scoring_buy_exclusion": {
                    "scoring_run_id": scoring_run.run_id,
                    "reason": buy_exclusion,
                    "outcome": ("buy" if plan.state == "active" else "watch")
                    if accumulating
                    else ("watch" if buy_excluded else "reduce"),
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

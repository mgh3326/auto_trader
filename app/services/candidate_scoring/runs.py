"""Immutable snapshots of candidate scoring inputs and results."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.add_ons import (
    AddOnInputs,
    attach_add_on_plans,
    compare_accounts,
)
from app.services.candidate_scoring.changes import RECEIPT_FIELD
from app.services.candidate_scoring.policy import Market, Policy
from app.services.candidate_scoring.price_factors import PRICE_FACTOR_NAMES
from app.services.candidate_scoring.provisional import (
    FACTOR_MARKETS,
    FACTOR_SOURCES,
    USED_LABEL,
    UnusedReason,
    inapplicable_factors,
)
from app.services.candidate_scoring.ranking import (
    BOARDS,
    Board,
    Candidate,
    CandidateResult,
    FactorRule,
    Observation,
    rank_candidates,
    rank_funding,
)
from app.services.market_events.session_calendar import regular_session_bounds

_INSERT = text("""
    INSERT INTO review.candidate_scoring_runs (id, market, venue, session, cutoff_at, payload)
    VALUES (:id, :market, :venue, :session, :cutoff_at, :payload)
""").bindparams(bindparam("payload", type_=JSONB))


_NAME_QUERIES = {
    "kr": "SELECT symbol, name FROM public.kr_symbol_universe WHERE symbol IN :symbols",
    "us": """
        SELECT symbol, coalesce(nullif(btrim(name_en), ''), name_kr) AS name
        FROM public.us_symbol_universe WHERE symbol IN :symbols
    """,
    "upbit": """
        SELECT market AS symbol, korean_name AS name FROM public.upbit_symbol_universe
        WHERE market IN :symbols
    """,
    "binance": """
        SELECT venue_symbol AS symbol, base_asset AS name FROM public.crypto_instruments
        WHERE venue = 'binance' AND product = 'usdm_futures' AND quote_asset = 'USDT'
          AND venue_symbol IN :symbols
    """,
}


def _observation(item: Observation | None) -> dict[str, str] | None:
    if item is None:
        return None
    return {
        "value": str(item.value),
        "source": item.source,
        "event_at": item.event_at.isoformat(),
        "first_observed_at": item.first_observed_at.isoformat(),
    }


def _score(value: Fraction | None) -> str | None:
    return str(value) if value is not None else None


def run_context(market: Market, cutoff: datetime) -> dict[str, str]:
    venue = {"kr": "KRX", "us": "US", "upbit": "UPBIT", "binance": "BINANCE"}[market]
    session = "continuous"
    if market in ("kr", "us"):
        zone = ZoneInfo("Asia/Seoul" if market == "kr" else "America/New_York")
        bounds = regular_session_bounds(market, cutoff.astimezone(zone).date())
        if bounds is None:
            session = "closed"
        elif cutoff < bounds[0]:
            session = "pre_regular"
        elif cutoff < bounds[1]:
            session = "regular"
        else:
            session = "post_regular"
    return {"venue": venue, "session": session}


# Board -> the row field that stores its exact score.
SCORE_FIELDS: dict[Board, str] = {
    "buy": "buy_strength",
    "sell": "reduce_basis",
    "cash_raising": "funding_priority",
    "futures_close": "reduce_basis",
    "futures_short": "short_strength",
}
REDUCE_BOARDS = frozenset({"sell", "futures_close"})
# Boards whose rows come from a confirmed holdings or position snapshot.
HOLDINGS_BOARDS = frozenset({"sell", "cash_raising", "futures_close"})
_SCORE_KEYS = ("buy_strength", "reduce_basis", "funding_priority", "short_strength")


def _exclusion_details(row: CandidateResult) -> list[dict[str, str]]:
    """Every exclusion that applies to one row, each with its own reason.

    ``exclusion_reason`` keeps the first applicable reason for existing
    readers. A market-risk row carries the Upbit state it was excluded for
    (for example ``upbit:warning``); an asset exclusion is listed as well.
    """
    details: list[dict[str, str]] = []
    if row.exclusion is not None:
        details.append({"reason": "market_risk", "detail": row.exclusion.source})
    if row.asset_exclusion is not None:
        details.append(
            {"reason": row.asset_exclusion, "detail": "asset_classification"}
        )
    return details


def _candidate(row: CandidateResult, board: Board) -> dict[str, Any]:
    field = SCORE_FIELDS[board]
    return {
        "symbol": row.symbol,
        "rank": row.rank,
        **{key: _score(row.score) if key == field else None for key in _SCORE_KEYS},
        "reduce_basis_unknown_reason": row.score_unavailable_reason
        if board in REDUCE_BOARDS
        else None,
        "score_unavailable_reason": row.score_unavailable_reason,
        "data_readiness": float(row.readiness) if row.readiness is not None else None,
        "pending_news": row.pending_news,
        "exclusion": _observation(row.exclusion),
        "exclusion_reason": "market_risk"
        if row.exclusion is not None
        else row.asset_exclusion,
        "exclusion_details": _exclusion_details(row),
        "market_risk": _observation(row.market_risk),
        "market_risk_state": (
            "excluded"
            if row.exclusion is not None
            else "clear"
            if row.market_risk is not None
            else "unknown"
        ),
        "factors": {
            name: {
                "observation": _observation(item.observation),
                "percentile": _score(item.percentile),
                "reason": item.reason,
                "usage": item.usage,
                "usage_reason": None,
            }
            for name, item in row.factors.items()
        },
    }


def _board_markets(market: Market) -> dict[Board, bool]:
    futures = market == "binance"
    return {
        "buy": True,
        "sell": not futures,
        "cash_raising": market in ("kr", "us"),
        "futures_close": futures,
        "futures_short": futures,
    }


def _holdings_hold(
    coverage: Mapping[str, Any] | None, stale: bool | None
) -> str | None:
    """Why rows from the holdings snapshot cannot be ranked at this cutoff."""
    if coverage is None:
        return "holdings_coverage_unknown"
    if coverage.get("holdings", "snapshot_unavailable") == "snapshot_unavailable":
        return "holdings_snapshot_unavailable"
    if coverage.get("missing_holdings_accounts"):
        return "holdings_snapshot_unavailable"
    if stale is None:
        return "holdings_snapshot_age_unknown"
    if stale:
        return "holdings_snapshot_stale"
    if coverage.get("holdings") == "snapshot_partial":
        return "holdings_snapshot_partial"
    return None


def _positions_hold(
    coverage: Mapping[str, Any] | None, stale: bool | None
) -> str | None:
    """Why confirmed USD-M positions cannot be ranked at this cutoff."""
    if coverage is None:
        return "position_snapshot_unavailable"
    if coverage.get("positions", "snapshot_unavailable") == "snapshot_unavailable":
        return "position_snapshot_unavailable"
    if stale is None:
        return "position_snapshot_age_unknown"
    if stale:
        return "position_snapshot_stale"
    return None


_UNAVAILABLE_SOURCES = frozenset(
    {
        "holdings_coverage_unknown",
        "holdings_snapshot_unavailable",
        "holdings_read_failed",
        "position_snapshot_unavailable",
    }
)


def _empty_reason(board: Board, market: Market) -> str:
    """Why a board has no candidate rows at all. Never reads as "no signal"."""
    if board == "buy":
        return (
            "no_stored_usdm_daily_bars"
            if market == "binance"
            else "no_candidate_source_rows"
        )
    return f"no_{board}_candidates"


def _state(
    rows: list[dict[str, Any]], hold: str | None, empty_reason: str | None = None
) -> dict[str, Any]:
    if not rows:
        if hold in _UNAVAILABLE_SOURCES:
            return {"state": "unavailable", "reason": hold}
        if hold in {
            "holdings_snapshot_stale",
            "holdings_snapshot_age_unknown",
            "holdings_snapshot_partial",
            "position_snapshot_stale",
            "position_snapshot_age_unknown",
        }:
            return {"state": "held", "reason": hold}
        return {"state": "empty", "reason": empty_reason}
    if hold is not None:
        return {"state": "held", "reason": hold}
    if all(row["rank"] is None for row in rows):
        return {"state": "empty", "reason": "no_ranked_candidates"}
    return {"state": "ranked", "reason": None}


def _validation_entry(
    state: str,
    *,
    source: str | None,
    source_state: str,
    first: Any = None,
    first_reason: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "validation_state": state,
        "source": source,
        "source_state": source_state,
        "first_stored_session": first.isoformat()
        if hasattr(first, "isoformat")
        else first,
        "first_stored_session_reason": first_reason,
        "source_reason": reason,
    }


def _factor_validation(
    policy: Policy,
    market: str,
    sources: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Per factor: validation state, source and that source's first stored session.

    Provisional factors (hk 7856) carry the evidence hk 7858 needs to validate
    them. Applicability is a property of the factor and the run's market, never
    of what a read happened to return: a factor outside its declared markets is
    ``not_applicable``, a tracked factor whose evidence is missing is
    ``unavailable``/``evidence_missing``, and ``not_tracked`` is reserved for
    factors with no source at all.
    """
    entries: dict[str, dict[str, Any]] = {}
    runtime = sources or {}
    for name in policy.factors["buy"]:
        state = policy.factor_validation.get(name, "validated")
        declared = FACTOR_SOURCES.get(name)
        if declared is None:
            entries[name] = _validation_entry(
                state,
                source=None,
                source_state="not_tracked",
                first_reason="not_tracked",
            )
            continue
        if market not in FACTOR_MARKETS[name]:
            entries[name] = _validation_entry(
                state,
                source=declared,
                source_state="not_applicable",
                first_reason="not_applicable",
            )
            continue
        evidence = runtime.get(name)
        if evidence is None:
            entries[name] = _validation_entry(
                state,
                source=declared,
                source_state="unavailable",
                first_reason="no_stored_session",
                reason="evidence_missing",
            )
            continue
        first = evidence.get("first_stored_session")
        first_reason = evidence.get("first_stored_session_reason")
        if first_reason is None and first is None:
            first_reason = "no_stored_session"
        entries[name] = _validation_entry(
            state,
            source=evidence.get("source", declared),
            source_state=evidence.get("source_state", "wired"),
            first=first,
            first_reason=first_reason,
            reason=evidence.get("source_reason"),
        )
    return entries


# Ranking reasons (``FactorResult.reason``) that mean the value's time could
# not be proven before the cutoff.
_TIME_UNPROVEN = frozenset(
    {"timestamp_unproven", "event_at_or_after_cutoff", "observed_at_or_after_cutoff"}
)


def _provisional_entry(
    factor: Mapping[str, Any] | None,
    weight: Any,
    reader: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """One provisional factor on one row: used, or exactly one unused reason.

    ``used`` means the factor's value was admitted by the ranking checks and
    carries the provisional (half) weight. Otherwise the reader's own verdict
    for the symbol wins; without one, the ranking's reason is mapped onto the
    closed set (a stale value -> ``stale``, an unproven time ->
    ``time_unproven``, anything else -> ``not_collected``).
    """
    if factor is not None and factor["usage"] == "used":
        observation = factor["observation"]
        return {
            "state": "used",
            "reason": None,
            "value": observation["value"],
            "weight": str(weight),
            "source": (reader or {}).get("source") or observation["source"],
            "label": USED_LABEL,
            **(
                {"provisional": reader["provisional"]}
                if reader and "provisional" in reader
                else {}
            ),
        }
    reason: UnusedReason | None = (reader or {}).get("reason")
    if reason is None:
        if factor is not None and factor["usage"] == "present_but_stale":
            reason = "stale"
        elif factor is not None and factor["reason"] in _TIME_UNPROVEN:
            reason = "time_unproven"
        else:
            reason = "not_collected"
    return _unused(reason)


def _unused(reason: UnusedReason) -> dict[str, Any]:
    return {
        "state": "unused",
        "reason": reason,
        "value": None,
        "weight": None,
        "source": None,
        "label": None,
    }


def _provisional_block(
    row: Mapping[str, Any],
    board: Board,
    market: str,
    names: Sequence[str],
    rules: Mapping[str, FactorRule] | None,
    sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Every provisional factor of the policy for one scored row (hk 7900)."""
    block: dict[str, dict[str, Any]] = {}
    for name in names:
        if rules is None or market not in FACTOR_MARKETS.get(name, frozenset()):
            # The board does not score this factor, or its market has no source.
            block[name] = _unused("not_applicable")
            continue
        reader = (sources.get(name) or {}).get("symbols", {}).get(row["symbol"])
        block[name] = _provisional_entry(
            row["factors"].get(name), rules[name].weight, reader
        )
    return block


def _factor_source_counts(
    boards: Mapping[Board, Sequence[Mapping[str, Any]]],
    sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, int]]:
    counts = {}
    for name in (
        "rsi_5m",
        "sector_strength",
        "event_direction",
        "intraday_investor_flow",
    ):
        evidence = sources.get(name, {})
        used = set()
        for rows in boards.values():
            for row in rows:
                if row["rank"] is None:
                    continue
                factor = row["provisional_factors"].get(name)
                if (
                    factor
                    and factor["state"] == "used"
                    and (name != "event_direction" or factor["source"] == "toss_ai")
                ):
                    used.add(row["symbol"])
        counts[name] = {
            "loaded": evidence.get("loaded", 0),
            "usable_before_cutoff": evidence.get("usable_before_cutoff", 0),
            "used": len(used),
        }
    return counts


def build_payload(
    universe: Mapping[Board, Sequence[Candidate]],
    cutoff: datetime,
    market: Market,
    policy: Policy,
    coverage: Mapping[str, Any] | None = None,
    factor_sources: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    add_ons: AddOnInputs | None = None,
) -> dict[str, Any]:
    inapplicable = {
        "kr": set(),
        "us": {"investor_flow", "consensus_revision", "disclosure_direction"},
        "upbit": {
            "investor_flow",
            "consensus_revision",
            "disclosure_direction",
            "earnings_distance",
        },
        "binance": {
            "investor_flow",
            "consensus_revision",
            "disclosure_direction",
            "earnings_distance",
        },
    }[market]
    if market != "kr":
        inapplicable.add("common_preferred_comovement")
    inapplicable |= inapplicable_factors(market)
    # Provisional factors add rank weight but never gate a board: they are not
    # part of the readiness denominator until hk 7858 validates them.
    provisional = policy.provisional_factors
    holdings: dict[str, Any] = {}
    stale = None
    if coverage is not None:
        holdings["holdings_snapshot_state"] = coverage.get(
            "holdings", "snapshot_unavailable"
        )
        oldest = coverage.get("holdings_oldest_observed_at")
        holdings["holdings_oldest_observed_at"] = oldest
        stale = (
            None
            if oldest is None
            else cutoff - datetime.fromisoformat(oldest)
            > timedelta(days=policy.holdings_stale_after_days)
        )
        holdings["holdings_snapshot_stale"] = stale
    held = _holdings_hold(coverage, stale)
    account_states = {}
    excluded_accounts = {}
    if coverage is not None:
        for account, details in coverage.get("holdings_accounts", {}).items():
            state = details["state"]
            if state != "read_failed" and (
                cutoff - datetime.fromisoformat(details["observed_at"])
                > timedelta(days=policy.holdings_stale_after_days)
            ):
                state = "stale"
            account_states[account] = {
                "state": state,
                "last_good_snapshot_at": details["last_good_snapshot_at"],
            }
        excluded_accounts = coverage.get("excluded_holdings_accounts", {})
    statuses = {item["state"] for item in account_states.values()}
    if "read_failed" in statuses:
        held = "holdings_read_failed"

    applies = _board_markets(market)
    for board, candidates in universe.items():
        if candidates and not applies[board]:
            raise ValueError(f"{market} has no {board} board")
    board_rules: dict[Board, Mapping[str, FactorRule]] = {
        "buy": policy.factors["buy"],
        "sell": policy.factors["sell"],
        "futures_close": policy.factors["sell"],
        "futures_short": policy.factors["sell"],
    }
    positions_stale: bool | None = None
    positions_hold: str | None = "position_snapshot_unavailable"
    if coverage is not None and market == "binance":
        oldest_positions = coverage.get("positions_oldest_observed_at")
        positions_stale = (
            None
            if oldest_positions is None
            else cutoff - datetime.fromisoformat(oldest_positions)
            > timedelta(days=policy.holdings_stale_after_days)
        )
        positions_hold = _positions_hold(coverage, positions_stale)
    if coverage is not None and market == "binance":
        # futures_close rows are ranked from the confirmed USD-M position
        # snapshot, not from spot holdings: derive their provenance keys from
        # the positions coverage so ranked rows never report the spot feed as
        # their source.
        positions_state = coverage.get("positions", "snapshot_unavailable")
        holdings = {
            "holdings_snapshot_state": (
                "snapshot_available"
                if positions_state in ("snapshot_available", "confirmed_empty")
                else "snapshot_unavailable"
            ),
            "holdings_oldest_observed_at": coverage.get("positions_oldest_observed_at"),
            "holdings_snapshot_stale": positions_stale,
        }
    holds: dict[Board, str | None] = {
        "buy": None,
        "sell": held,
        "futures_close": positions_hold,
        "futures_short": None,
    }

    provisional_names = [name for name in policy.factors["buy"] if name in provisional]
    runtime_sources = factor_sources or {}

    def rows(board: Board, results: list[CandidateResult]) -> list[dict[str, Any]]:
        extra = holdings if board in HOLDINGS_BOARDS else {}
        discovered_sources = (
            (coverage or {}).get("candidate_sources", {}).get(board, {})
        )
        stored = []
        for row in results:
            candidate = {**_candidate(row, board), **extra}
            candidate["provisional_factors"] = _provisional_block(
                candidate,
                board,
                market,
                provisional_names,
                board_rules.get(board),
                runtime_sources,
            )
            if source := discovered_sources.get(row.symbol):
                candidate["candidate_sources"] = [source]
            if board == "buy":
                # hk 8079 separates a buy row from the add_on row a held symbol
                # gets. Rows stored before that carry no key (served as null).
                candidate["row_kind"] = "new_entry"
            stored.append(candidate)
        return stored

    def ranked_rows(
        board: Board, candidates: Sequence[Candidate]
    ) -> list[dict[str, Any]]:
        rules = board_rules[board]
        return rows(
            board,
            rank_candidates(
                candidates,
                cutoff,
                rules,
                applicable=rules.keys() - inapplicable - provisional,
                minimum_readiness=policy.minimum_rank_readiness,
                required_factors=policy.required_buy_factors[market]
                if board in ("buy", "futures_short")
                else (),
                held_reason=holds[board],
            ),
        )

    discovered = universe.get("buy", ())
    if add_ons is not None:
        discovered = [
            candidate
            for candidate in discovered
            if candidate.symbol in add_ons.discovered_buys
        ]
    boards = {
        board: ranked_rows(
            board, discovered if board == "buy" else universe.get(board, ())
        )
        for board in board_rules
    }
    ranked_buys = sum(row["rank"] is not None for row in boards["buy"])
    add_on_comparison = None
    if add_ons is not None:
        fresh_accounts = {
            ref
            for ref, account in add_ons.accounts.items()
            if account.complete
            and cutoff - account.observed_at
            <= timedelta(days=policy.holdings_stale_after_days)
        }
        eligible_adds = {
            symbol
            for symbol, evidence in add_ons.evidence.items()
            if not evidence["reason"]
            and fresh_accounts.intersection(evidence["post_add_concentration"])
        }
        # Keep discovery rows and ranks intact for existing consumers. The
        # account comparison uses a joint research pool so scores share a basis.
        research = (
            ranked_rows(
                "buy",
                [
                    candidate
                    for candidate in universe.get("buy", ())
                    if candidate.symbol in add_ons.discovered_buys
                    or candidate.symbol in eligible_adds
                ],
            )
            if eligible_adds
            else boards["buy"]
        )
        for row in research:
            symbol = row["symbol"]
            if symbol not in eligible_adds or row["rank"] is None:
                continue
            evidence = add_ons.evidence[symbol]
            boards["buy"].append(
                {
                    **row,
                    "row_kind": "add_on",
                    "add_on_evidence": {
                        **{
                            key: value
                            for key, value in evidence.items()
                            if key != "reason"
                        },
                        "post_add_concentration": {
                            ref: values
                            for ref, values in evidence[
                                "post_add_concentration"
                            ].items()
                            if ref in fresh_accounts
                        },
                    },
                }
            )
        add_on_comparison = compare_accounts(
            research,
            add_ons,
            cutoff,
            policy.holdings_stale_after_days,
        )
        if market == "upbit":
            attach_add_on_plans(boards["buy"], boards["sell"], add_ons, cutoff)
    holds["cash_raising"] = held or (None if ranked_buys else "no_ranked_buy_to_fund")
    boards["cash_raising"] = rows(
        "cash_raising",
        rank_funding(
            universe.get("cash_raising", ()),
            cutoff,
            policy.cash_raising_order_factor,
            held_reason=holds["cash_raising"],
        ),
    )
    # A complete empty snapshot is an explicit upstream fact. Candidate-list
    # emptiness or a spot holdings snapshot cannot establish it. Only a
    # fresh confirmed-empty position snapshot reports no_positions.
    confirmed_flat = (
        coverage is not None
        and coverage.get("positions") == "confirmed_empty"
        and positions_stale is False
        and not boards["futures_close"]
    )
    if confirmed_flat:
        holds["futures_close"] = None
    states: dict[str, dict[str, Any]] = {}
    for board in BOARDS:
        if not applies[board]:
            states[board] = {"state": "not_applicable", "reason": None}
        else:
            states[board] = _state(
                boards[board],
                holds[board],
                "no_positions"
                if board == "futures_close" and confirmed_flat
                else _empty_reason(board, market),
            )
    for board in ("sell", "cash_raising"):
        if (
            not applies[board]
            or coverage is None
            or "holdings_accounts" not in coverage
        ):
            continue
        state = states[board]
        if not boards[board] and held is None:
            if coverage.get("holdings_scope_missing"):
                state.update(
                    state="unavailable", reason="holdings_snapshot_unavailable"
                )
            elif statuses == {"confirmed_empty"}:
                state["reason"] = "confirmed_empty"
        state["holdings_accounts"] = account_states
        state["excluded_holdings_accounts"] = excluded_accounts
        state["missing_holdings_accounts"] = coverage.get(
            "missing_holdings_accounts", []
        )
    if applies["cash_raising"]:
        states["cash_raising"]["ranked_buy_candidates"] = ranked_buys
    price_basis_at = max(
        (
            datetime.fromisoformat(factor["observation"]["event_at"])
            for rows_on_board in boards.values()
            for row in rows_on_board
            for name, factor in row["factors"].items()
            if name in PRICE_FACTOR_NAMES and factor["usage"] == "used"
        ),
        default=None,
    )
    return {
        "price_basis_at": price_basis_at.isoformat()
        if price_basis_at is not None
        else None,
        "price_basis": "latest_price_factor_bar"
        if price_basis_at is not None
        else None,
        "price_basis_reason": "no_used_price_factors"
        if price_basis_at is None
        else None,
        "policy_version": policy.version,
        "cost_bps": str(policy.cost_bps[market]),
        "horizons": list(policy.horizons[market]),
        "minimum_rank_readiness": str(policy.minimum_rank_readiness),
        "required_buy_factors": list(policy.required_buy_factors[market]),
        "holdings_stale_after_days": policy.holdings_stale_after_days,
        "cash_raising_order_factor": policy.cash_raising_order_factor,
        "factor_validation": _factor_validation(policy, market, factor_sources),
        "factor_source_counts": _factor_source_counts(boards, factor_sources or {}),
        "rules": {
            board: {
                name: {"direction": rule.direction, "weight": str(rule.weight)}
                for name, rule in rules.items()
            }
            for board, rules in board_rules.items()
        },
        "board_states": states,
        **(
            {"add_on_comparison": add_on_comparison}
            if add_on_comparison is not None
            else {}
        ),
        **{board: boards[board] for board in BOARDS},
    }


async def append_run(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    universe: Mapping[Board, Sequence[Candidate]],
    policy: Policy,
    coverage: Mapping[str, Any],
    factor_sources: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    trigger: Mapping[str, Any] | None = None,
    receipt_state: Mapping[str, Any] | None = None,
    add_ons: AddOnInputs | None = None,
) -> UUID:
    """Insert one scoring snapshot. The caller owns the transaction."""
    run_id = uuid4()
    await db.execute(
        _INSERT,
        {
            "id": run_id,
            "market": market,
            **run_context(market, cutoff),
            "cutoff_at": cutoff,
            "payload": {
                **build_payload(
                    universe,
                    cutoff,
                    market,
                    policy,
                    coverage,
                    factor_sources,
                    add_ons=add_ons,
                ),
                "coverage": dict(coverage),
                **({"trigger": dict(trigger)} if trigger is not None else {}),
                **(
                    {RECEIPT_FIELD: dict(receipt_state)}
                    if receipt_state is not None
                    else {}
                ),
            },
        },
    )
    return run_id


async def read_names(
    db: AsyncSession, market: Market, symbols: set[str]
) -> dict[str, str]:
    if not symbols:
        return {}
    query = text(_NAME_QUERIES[market]).bindparams(bindparam("symbols", expanding=True))
    rows = (await db.execute(query, {"symbols": sorted(symbols)})).mappings()
    names: dict[str, str] = {}
    for row in rows:
        name = (row["name"] or "").strip()
        if name:
            names[row["symbol"]] = name
    return names


async def read_run(
    db: AsyncSession,
    market: Market | None,
    run_id: UUID | None = None,
    *,
    include_receipts: bool = False,
) -> dict[str, Any] | None:
    if market is None and run_id is None:
        raise ValueError("market or run_id is required")
    base = """
        SELECT id, market, venue, session, cutoff_at, stored_at, payload
        FROM review.candidate_scoring_runs
        WHERE (CAST(:market AS text) IS NULL OR market = :market)
    """
    query = (
        base + " AND id = :id"
        if run_id is not None
        else base + " ORDER BY cutoff_at DESC, stored_at DESC, id DESC LIMIT 1"
    )
    row = (
        (await db.execute(text(query), {"market": market, "id": run_id}))
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return {
        "run_id": str(row["id"]),
        "market": row["market"],
        "venue": row["venue"],
        "session": row["session"],
        "as_of": row["cutoff_at"].isoformat(),
        "cutoff_at": row["cutoff_at"].isoformat(),
        "stored_at": row["stored_at"].isoformat(),
        **{
            key: value
            for key, value in row["payload"].items()
            if include_receipts or key != RECEIPT_FIELD
        },
    }


async def list_runs(
    db: AsyncSession, market: Market, limit: int = 100
) -> list[dict[str, Any]]:
    """List recent run metadata for a market without loading board payloads."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    rows = (
        (
            await db.execute(
                text("""
                SELECT id, market, venue, session, cutoff_at, stored_at,
                       payload->>'policy_version' AS policy_version, payload->'trigger' AS trigger
                FROM review.candidate_scoring_runs
                WHERE market = :market
                ORDER BY cutoff_at DESC, stored_at DESC, id DESC
                LIMIT :limit
            """),
                {"market": market, "limit": limit},
            )
        )
        .mappings()
        .all()
    )
    return [
        {
            "run_id": str(row["id"]),
            "market": row["market"],
            "venue": row["venue"],
            "session": row["session"],
            "cutoff_at": row["cutoff_at"].isoformat(),
            "stored_at": row["stored_at"].isoformat(),
            "policy_version": row["policy_version"],
            **({"trigger": row["trigger"]} if row.get("trigger") is not None else {}),
        }
        for row in rows
    ]


def top_candidates(run: dict[str, Any], limit: int) -> dict[str, Any]:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    return {
        **run,
        **{
            board: run[board][:limit]
            for board in BOARDS
            if isinstance(run.get(board), list)
        },
    }


async def read_run_page(
    db: AsyncSession, market: Market, limit: int, offset: int
) -> dict[str, Any]:
    """Count saved rows on each board without transferring their payloads."""
    rows = (
        (
            await db.execute(
                text(RUN_PAGE_SQL),
                {"market": market, "limit": limit + 1, "offset": offset},
            )
        )
        .mappings()
        .all()
    )
    return run_page_from_rows(rows, limit, offset)


# Each jsonb call on a stored payload detoasts it again (~86 kB per run). The
# inner `payload || '{}'` materialises one in-memory jsonb per row, so the
# outer `->` and `jsonb_array_length` calls read that copy. The LIMIT/OFFSET
# keeps the subquery from being flattened into the outer query, and the outer
# rows keep the subquery's ORDER BY, which a subquery scan preserves.
RUN_PAGE_SQL = """
    SELECT run_id, market, venue, session, cutoff_at, stored_at,
           p->>'policy_version' AS policy_version,
           p->'trigger' AS trigger,
           p->>'price_basis_at' AS price_basis_at,
           p->>'price_basis' AS price_basis,
           p->>'price_basis_reason' AS price_basis_reason,
           jsonb_array_length(p->'buy') AS buy_count,
           jsonb_array_length(p->'sell') AS sell_count,
           jsonb_array_length(p->'cash_raising') AS cash_raising_count,
           jsonb_array_length(p->'futures_close') AS futures_close_count,
           jsonb_array_length(p->'futures_short') AS futures_short_count
    FROM (
        SELECT id AS run_id, market, venue, session, cutoff_at, stored_at,
               payload || CAST('{}' AS jsonb) AS p
        FROM review.candidate_scoring_runs
        WHERE market = :market
        ORDER BY cutoff_at DESC, stored_at DESC, id DESC
        LIMIT :limit OFFSET :offset
    ) page
"""


def run_page_from_rows(
    rows: Sequence[Mapping[str, Any]], limit: int, offset: int
) -> dict[str, Any]:
    """Shape RUN_PAGE_SQL rows into the run page response (pure)."""
    return {
        "runs": [
            {
                **{
                    key: row[key]
                    for key in (
                        "run_id",
                        "market",
                        "venue",
                        "session",
                        "cutoff_at",
                        "stored_at",
                        "policy_version",
                    )
                },
                **(
                    {"trigger": row["trigger"]}
                    if row.get("trigger") is not None
                    else {}
                ),
                "price_basis_at": row.get("price_basis_at"),
                "price_basis": row.get("price_basis"),
                "price_basis_reason": row.get("price_basis_reason")
                or ("not_recorded" if row.get("price_basis_at") is None else None),
                # A board absent from an older run has no count (null).
                "board_counts": {board: row.get(f"{board}_count") for board in BOARDS},
            }
            for row in rows[:limit]
        ],
        "next_offset": offset + limit if len(rows) > limit else None,
    }

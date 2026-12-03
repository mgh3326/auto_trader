"""Plan candidates taken from a stored candidate-scoring run (hk 7906).

The operator reads buy and sell candidates on the scoring boards and wants the
same symbols to carry buy-zone levels, so a build can name a scoring run instead
of the screener. This module is pure: it parses a stored run payload, orders its
candidates for one plan market and decides whether a ``latest`` selection is
current enough to use. The database read stays in
:mod:`app.services.level_plans.readers`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import readers

if TYPE_CHECKING:
    from app.services.candidate_scoring.inputs import HeldAccount

__all__ = [
    "MAX_RUN_AGE",
    "SCORING_MARKET",
    "SKIP_REASON",
    "HeldPositions",
    "Resolution",
    "ScoringPick",
    "ScoringRun",
    "Selection",
    "parse_run",
    "holdings_state",
    "resolve_held",
    "resolve",
    "select",
]

#: How old a ``latest`` scoring run may be and still build plans. A scoring run
#: is a snapshot of the market at its cutoff; six hours is the operator's bound
#: between two scheduled scoring rounds of the slowest market.
MAX_RUN_AGE: Final = timedelta(hours=6)

#: Plan market -> the scoring-run market whose boards rank it. ``binance`` and
#: ``us_day`` have no mapping (see ``SKIP_REASON``).
SCORING_MARKET: Final[dict[str, str]] = {
    "kr": "kr",
    "kr_nxt": "kr",
    "us": "us",
    "upbit": "upbit",
}

#: Plan markets a scoring run never builds, with the closed reason. ``binance``
#: scoring ranks USD-M futures while the ``binance`` plan prices USDT spot, and
#: no scoring run ranks the US day market.
SKIP_REASON: Final[dict[str, str]] = {
    "binance": "plan_product_unsupported",
    "us_day": "scoring_market_unmapped",
}

#: Boards a plan takes candidates from, in selection order.
BOARDS: Final[tuple[str, ...]] = ("buy", "sell")
#: The stored row field that carries each board's exact score.
SCORE_FIELD: Final[dict[str, str]] = {"buy": "buy_strength", "sell": "reduce_basis"}

#: Why a build fell back to the screener when a scoring run was requested.
FALLBACK_REASONS: Final[tuple[str, ...]] = (
    "no_recent_scoring_run",
    "scoring_run_not_found",
    "scoring_run_market_mismatch",
)


@dataclass(frozen=True, slots=True)
class ScoringPick:
    """One stored board row, as the plan inputs record it."""

    symbol: str
    board: str
    rank: int | None
    score: str | None
    #: The run's own reason for leaving the row unranked, kept as stored.
    exclusion_reason: str | None = None
    score_unavailable_reason: str | None = None
    #: ``new_entry`` or ``add_on`` on the buy board (hk 8079); ``None`` for a row
    #: a run stored before the key existed.
    row_kind: str | None = None

    @property
    def unranked_reason(self) -> str:
        """Why the run gave this row no rank (``not_ranked`` if it said nothing)."""
        return self.exclusion_reason or self.score_unavailable_reason or "not_ranked"


@dataclass(frozen=True, slots=True)
class ScoringRun:
    run_id: str
    market: str
    cutoff_at: datetime
    stored_at: datetime
    boards: dict[str, tuple[ScoringPick, ...]] = field(default_factory=dict)
    #: The run's per-board state block (``board_states``), as stored.
    board_states: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Selection:
    """Ordered plan candidates and the board row each one came from.

    ``excluded`` maps a candidate the run kept off its buy board (and that no
    sell-board row holds) to the run's reason: it is recorded as ``watch`` and
    never gets a buy plan. ``held_excluded`` maps a symbol the run excluded from
    buys that a sell-board row holds: it keeps its reduce plan and the buy
    exclusion is only recorded.
    """

    symbols: tuple[str, ...]
    picks: dict[str, ScoringPick]
    excluded: dict[str, str] = field(default_factory=dict)
    held_excluded: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Resolution:
    """What a requested scoring run means for one plan market."""

    status: Literal["used", "fallback", "skipped"]
    reason: str | None
    run: ScoringRun | None


def parse_run(row: Mapping[str, Any]) -> ScoringRun:
    """Build the plan-facing view of a stored scoring run."""
    payload = row.get("payload") or {}
    boards: dict[str, tuple[ScoringPick, ...]] = {}
    for board in BOARDS:
        picks: list[ScoringPick] = []
        for item in payload.get(board) or ():
            if not isinstance(item, Mapping):
                continue
            symbol = item.get("symbol")
            if not isinstance(symbol, str) or not symbol:
                continue
            rank = item.get("rank")
            if not isinstance(rank, int) or isinstance(rank, bool):
                rank = None
            score = item.get(SCORE_FIELD[board])
            picks.append(
                ScoringPick(
                    symbol=symbol,
                    board=board,
                    rank=rank,
                    score=None if score is None else str(score),
                    exclusion_reason=_text(item.get("exclusion_reason")),
                    score_unavailable_reason=_text(
                        item.get("score_unavailable_reason")
                    ),
                    row_kind=_text(item.get("row_kind")),
                )
            )
        # Ranked rows first in rank order; a row without a rank keeps the end.
        picks.sort(key=lambda pick: (pick.rank is None, pick.rank or 0, pick.symbol))
        boards[board] = tuple(picks)
    return ScoringRun(
        run_id=str(row["id"]),
        market=row["market"],
        cutoff_at=row["cutoff_at"],
        stored_at=row["stored_at"],
        boards=boards,
        board_states=dict(payload.get("board_states") or {}),
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def holdings_state(run: ScoringRun) -> str:
    """What the run knows about holdings, with a failed read kept apart.

    ``read_failed`` (a holdings read failed) and ``unavailable`` (no usable
    snapshot) are never ``confirmed_empty`` (a complete read that found no
    positions). A run that stored no board state reports ``not_recorded``.
    """
    state = run.board_states.get("sell")
    if not isinstance(state, Mapping):
        return "not_recorded"
    if state.get("state") == "not_applicable":
        return "not_applicable"
    accounts = state.get("holdings_accounts")
    account_states = (
        {item.get("state") for item in accounts.values() if isinstance(item, Mapping)}
        if isinstance(accounts, Mapping)
        else set()
    )
    reason = state.get("reason")
    if "read_failed" in account_states or reason == "holdings_read_failed":
        return "read_failed"
    if state.get("state") == "unavailable":
        return "unavailable"
    if state.get("state") == "held":
        return "unconfirmed"
    if reason == "confirmed_empty" or account_states == {"confirmed_empty"}:
        return "confirmed_empty"
    return "ok"


@dataclass(frozen=True, slots=True)
class HeldPositions:
    """Held quantities a reduce row may rely on, or why none may (hk 8024).

    ``usable`` is true only when the run's own holdings state is ``ok`` (or a
    confirmed-empty read) and the quantities re-read here are the very snapshots
    the run ranked its sell board from. A failed, stale, partial or unverifiable
    read is never turned into an empty position list: ``reason`` says which.
    """

    usable: bool
    reason: str | None
    #: Total held per symbol across the run's active accounts.
    quantities: dict[str, Decimal] = field(default_factory=dict)
    #: Per symbol, ``(account_ref, quantity)`` of each account that holds it.
    by_account: dict[str, tuple[tuple[str, Decimal], ...]] = field(default_factory=dict)


def resolve_held(run: ScoringRun, accounts: Sequence[HeldAccount]) -> HeldPositions:
    """Match a run's stored holdings state to the quantities re-read at its cutoff."""
    state = holdings_state(run)
    if state == "confirmed_empty" or state == "not_applicable":
        return HeldPositions(True, None)
    if state != "ok":
        return HeldPositions(False, f"holdings_{state}")
    stored = run.board_states.get("sell", {}).get("holdings_accounts")
    if not isinstance(stored, Mapping) or not stored:
        return HeldPositions(False, "holdings_accounts_unverified")
    by_ref = {account.ref: account for account in accounts}
    quantities: dict[str, Decimal] = {}
    by_account: dict[str, list[tuple[str, Decimal]]] = {}
    for ref, detail in sorted(stored.items()):
        if not isinstance(detail, Mapping):
            return HeldPositions(False, "holdings_accounts_unverified")
        if detail.get("state") == "confirmed_empty":
            continue
        account = by_ref.get(ref)
        good = _instant(detail.get("last_good_snapshot_at"))
        if (
            detail.get("state") != "ok"
            or account is None
            or not account.complete
            or good is None
            or good != account.observed_at
        ):
            return HeldPositions(False, "holdings_snapshot_mismatch")
        for symbol, quantity in account.quantities.items():
            quantities[symbol] = quantities.get(symbol, Decimal(0)) + quantity
            by_account.setdefault(symbol, []).append((ref, quantity))
    return HeldPositions(
        True,
        None,
        quantities,
        {symbol: tuple(items) for symbol, items in by_account.items()},
    )


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def select(
    run: ScoringRun,
    *,
    watchlist: Sequence[str] = (),
    limit: int,
    eligible: set[str] | None = None,
) -> Selection:
    """Order one plan market's candidates from the run's boards.

    Watchlist symbols come first (the operator's bounds still apply to them),
    then the buy board by rank up to ``limit``, then every sell-board symbol.
    A buy row the run left unranked (excluded or not scored) is never a buy
    candidate: a watchlisted symbol with such a row is still listed, but in
    ``Selection.excluded`` with the run's reason, so it is recorded as ``watch``
    instead of getting a buy plan. A symbol the sell board also holds is a held
    position and may still yield a reduce plan (``held_excluded`` only records
    the buy exclusion). ``eligible`` filters a market that can only trade some
    symbols (``kr_nxt``).

    A symbol with both a ranked new-entry buy row and a ranked add_on row
    yields one candidate, taken from the new-entry row (hk 8079); the add_on row
    is used only when no ranked new-entry row exists. The picked row's kind is
    kept on :class:`ScoringPick` for the plan inputs (``scoring_row_kind``).
    """
    symbols: list[str] = []
    picks: dict[str, ScoringPick] = {}
    seen: set[str] = set()
    sell_symbols = {pick.symbol for pick in run.boards.get("sell", ())}
    buy = run.boards.get("buy", ())
    # One symbol can hold two ranked buy rows: its new-entry row and the add_on
    # row a held symbol gets (hk 8079). The new-entry row wins; the add_on row
    # is the candidate only when no ranked new-entry row exists for the symbol.
    ranked_buy = {pick.symbol for pick in buy if pick.rank is not None}
    new_entry_ranked = {
        pick.symbol
        for pick in buy
        if pick.rank is not None and pick.row_kind != "add_on"
    }
    unranked = {
        pick.symbol: pick
        for pick in buy
        if pick.rank is None and pick.symbol not in ranked_buy
    }
    excluded: dict[str, str] = {}
    held_excluded: dict[str, str] = {}

    def add(symbol: str) -> None:
        if symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)

    for symbol in sorted(watchlist):
        if eligible is None or symbol in eligible:
            add(symbol)
            if symbol in unranked and symbol not in sell_symbols:
                excluded[symbol] = unranked[symbol].unranked_reason

    added = 0
    for pick in buy:
        if added >= limit:
            break
        if pick.rank is None:
            # The run stored this row without a rank: it was excluded (market
            # risk, asset class) or not scored (missing required factor, below
            # minimum readiness). Such a row is not a buy candidate.
            continue
        if pick.row_kind == "add_on" and pick.symbol in new_entry_ranked:
            # The symbol's new-entry row is the buy candidate (hk 8079 rule).
            continue
        if eligible is not None and pick.symbol not in eligible:
            continue
        picks.setdefault(pick.symbol, pick)
        add(pick.symbol)
        added += 1

    for pick in run.boards.get("sell", ()):
        if eligible is not None and pick.symbol not in eligible:
            continue
        # A symbol on both boards keeps its buy row: it is the ranked entry.
        picks.setdefault(pick.symbol, pick)
        add(pick.symbol)
        if pick.symbol in unranked:
            held_excluded[pick.symbol] = unranked[pick.symbol].unranked_reason

    return Selection(
        symbols=tuple(symbols),
        picks=picks,
        excluded=excluded,
        held_excluded=held_excluded,
    )


async def resolve(
    db: AsyncSession, plan_market: str, selection: str, now: datetime
) -> Resolution:
    """Decide which scoring run, if any, feeds ``plan_market``.

    ``selection`` is ``latest`` (the newest run of the mapped scoring market
    within :data:`MAX_RUN_AGE`) or a run id. A market with no mapping is
    skipped; everything else that cannot use a run falls back to the screener.
    """
    skip = SKIP_REASON.get(plan_market)
    if skip is not None:
        return Resolution(status="skipped", reason=skip, run=None)
    scoring_market = SCORING_MARKET[plan_market]
    if selection == "latest":
        row = await readers.scoring_run(
            db, market=scoring_market, since=now - MAX_RUN_AGE
        )
        if row is None:
            return Resolution("fallback", "no_recent_scoring_run", None)
    else:
        row = await readers.scoring_run(db, run_id=selection)
        if row is None:
            return Resolution("fallback", "scoring_run_not_found", None)
        if row["market"] != scoring_market:
            return Resolution("fallback", "scoring_run_market_mismatch", None)
    return Resolution(status="used", reason=None, run=parse_run(row))

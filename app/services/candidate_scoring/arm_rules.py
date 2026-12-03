"""hk 7590: price-only vs price + event arms over stored candidate scores (pure).

No database, network, clock or broker imports. Every number the comparison uses
is in this module and ``RULE_SHA256`` pins them, so two reports built with
different rules can never be read as the same comparison.

Arms, decided on the same stored candidates at the same decision time (the
pattern of the hk 7360 recorder):

* ``A``  price-only: the price score built from the stored price-factor
  percentiles clears ``PRICE_SCORE_MIN``.
* ``B``  price + event: A AND at least one non-price input (disclosure, news,
  earnings, exchange notice) is usable at the decision time.
* ``C``  price-only with B's trade count: in each decision group the top ``k``
  eligible candidates by price score, where ``k`` is the number of B entries in
  that group. ``k`` is known at the decision time, so C is causal.

The stored scores are read, never rewritten: the price score is a derived value
of this report only.

Fills (rules of hk doc plan/2026-11-30/at-verification-after-1130-retro): a
bar touching a price is not a fill. A buy fills at the next ask after the
decision, an exit at the next bid after the exit time, both only when the quote
shows enough size for the fixed notional. No quote means the fill is unknown.
Unsupported session, zero funds, refused permission and unfilled are separate
outcomes; none of them is a loss or a zero.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from fractions import Fraction

STRATEGY_VERSION = "candidate-arm-comparison-v1"

ARM_A = "A"
ARM_B = "B"
ARM_C = "C"
ARMS = (ARM_A, ARM_B, ARM_C)

SOURCE_RUN = "scoring_run"
SOURCE_DETECTION = "early_detection"

# ---- price score -----------------------------------------------------------

# Factors computed from bars and minute values only. Every core factor must have
# a stored percentile; the intraday factors count when the stored row has them.
CORE_PRICE_FACTORS = (
    "momentum",
    "distance_to_support",
    "rsi",
    "volatility",
    "turnover",
)
INTRADAY_PRICE_FACTORS = ("common_preferred_comovement", "traded_value_acceleration")
PRICE_SCORE_MIN = Fraction(4, 5)

# ---- non-price inputs ------------------------------------------------------

FAMILY_DISCLOSURE = "disclosure"
FAMILY_NEWS = "news"
FAMILY_EARNINGS = "earnings"
FAMILY_NOTICE = "notice"
# Families read per market; each is either provable by a stored collection
# partition or never provable (its absence stays ``not_collected``).
MARKET_FAMILIES: Mapping[str, tuple[str, ...]] = {
    "kr": (FAMILY_DISCLOSURE, FAMILY_NEWS),
    "us": (FAMILY_DISCLOSURE, FAMILY_EARNINGS, FAMILY_NEWS),
    "upbit": (FAMILY_NOTICE, FAMILY_NEWS),
    "binance": (FAMILY_NEWS,),
}
# (source, category, market) partitions that prove a family was collected.
COVERAGE_PARTITIONS: Mapping[tuple[str, str], tuple[tuple[str, str, str], ...]] = {
    ("kr", FAMILY_DISCLOSURE): (("dart", "disclosure", "kr"),),
    ("us", FAMILY_EARNINGS): (("benzinga", "earnings", "us"),),
}
CRYPTO_EVENT_LOOKBACK = timedelta(hours=24)
# A same-day partition proves coverage only when it finished this recently.
COVERAGE_MAX_GAP = timedelta(minutes=30)

INPUT_USABLE = "usable"
INPUT_RELEASE_TIME_UNKNOWN = "release_time_unknown"
INPUT_RECEIPT_UNKNOWN = "receipt_unknown"
INPUT_RECEIVED_LATE = "received_after_decision"
INPUT_REVISED = "revised_after_decision"
INPUT_RELEVANCE_UNKNOWN = "relevance_unknown"
INPUT_NOT_RELEVANT = "not_relevant"
# The stored row was written after the decision or its symbol link cannot be
# dated: its decision-time version is not provable.
INPUT_VERSION_UNPROVEN = "version_unproven"
VERSION_UNPROVEN = "unproven"
VERSION_REWRITTEN = "rewritten_after_cutoff"

STATE_FOUND = "found"
STATE_LATE = "late"
STATE_RELEVANCE_UNKNOWN = "relevance_unknown"
STATE_REVISED = "revised_after_decision"
STATE_RELEASE_UNKNOWN = "release_time_unknown"
STATE_VERSION_UNPROVEN = "version_unproven"
STATE_NOT_COLLECTED = "not_collected"
STATE_CHECKED_NONE = "checked_none_found"
# Overall state when nothing usable was found, first match wins.
_STATE_PRIORITY = (
    (STATE_LATE, (INPUT_RECEIVED_LATE, INPUT_RECEIPT_UNKNOWN)),
    (STATE_RELEVANCE_UNKNOWN, (INPUT_RELEVANCE_UNKNOWN,)),
    (STATE_REVISED, (INPUT_REVISED,)),
    (STATE_VERSION_UNPROVEN, (INPUT_VERSION_UNPROVEN,)),
    (STATE_RELEASE_UNKNOWN, (INPUT_RELEASE_TIME_UNKNOWN,)),
)

# ---- fills, cost and exits -------------------------------------------------

NOTIONAL: Mapping[str, Decimal] = {
    "kr": Decimal("1000000"),
    "us": Decimal("1000"),
    "upbit": Decimal("1000000"),
    "binance": Decimal("1000"),
}
CURRENCY: Mapping[str, str] = {
    "kr": "KRW",
    "us": "USD",
    "upbit": "KRW",
    "binance": "USDT",
}
# Round trip in basis points (candidate scoring policy v3); each fill pays half.
COST_BPS: Mapping[str, Decimal] = {
    "kr": Decimal("25"),
    "us": Decimal("10"),
    "upbit": Decimal("15"),
    "binance": Decimal("25"),
}
WHOLE_UNIT_MARKETS = frozenset({"kr", "us"})
CRYPTO_QTY_STEP = Decimal("0.00000001")
SUPPORTED_SESSIONS: Mapping[str, frozenset[str]] = {
    "kr": frozenset({"regular"}),
    "us": frozenset({"regular"}),
    "upbit": frozenset({"continuous"}),
    "binance": frozenset({"continuous"}),
}
QUOTE_MAX_DELAY = timedelta(seconds=60)
# Equity exits are scheduled this long before the regular close (the KRX
# closing auction starts ten minutes before the bell; continuous quotes end).
SESSION_EXIT_BEFORE_CLOSE = timedelta(minutes=15)
DETECTION_HORIZONS = ("30m", "60m", "session")
DETECTION_HORIZON_MINUTES: Mapping[str, int] = {"30m": 30, "60m": 60}
RUN_HORIZONS: Mapping[str, tuple[int, ...]] = {
    "kr": (1, 5),
    "us": (1, 5),
    "upbit": (1, 3),
    "binance": (1, 3),
}
HOLDINGS_STALE_AFTER = timedelta(days=7)

OUT_FILLED = "filled"
OUT_UNSUPPORTED_SESSION = "unsupported_session"
OUT_PERMISSION_REFUSED = "permission_refused"
OUT_ZERO_FUNDS = "zero_funds"
OUT_FILL_UNKNOWN = "fill_unknown"
OUT_UNFILLED = "unfilled"
ENTRY_OUTCOMES = (
    OUT_FILLED,
    OUT_UNSUPPORTED_SESSION,
    OUT_PERMISSION_REFUSED,
    OUT_ZERO_FUNDS,
    OUT_FILL_UNKNOWN,
    OUT_UNFILLED,
)
H_MEASURED = "measured"
H_EXIT_FILL_UNKNOWN = "exit_fill_unknown"
H_EXIT_UNFILLED = "exit_unfilled"
H_CROSSES_SESSION_END = "window_crosses_session_end"
H_CALENDAR_UNKNOWN = "calendar_unknown"
H_PENDING = "pending"
HORIZON_OUTCOMES = (
    H_MEASURED,
    H_EXIT_FILL_UNKNOWN,
    H_EXIT_UNFILLED,
    H_CROSSES_SESSION_END,
    H_CALENDAR_UNKNOWN,
    H_PENDING,
)


def _rule_payload() -> dict[str, object]:
    return {
        "strategy_version": STRATEGY_VERSION,
        "core_price_factors": list(CORE_PRICE_FACTORS),
        "intraday_price_factors": list(INTRADAY_PRICE_FACTORS),
        "price_score_min": str(PRICE_SCORE_MIN),
        "market_families": {k: list(v) for k, v in MARKET_FAMILIES.items()},
        "coverage_partitions": {
            f"{market}:{family}": [list(p) for p in parts]
            for (market, family), parts in COVERAGE_PARTITIONS.items()
        },
        "crypto_event_lookback_seconds": int(CRYPTO_EVENT_LOOKBACK.total_seconds()),
        "coverage_max_gap_seconds": int(COVERAGE_MAX_GAP.total_seconds()),
        "notional": {k: str(v) for k, v in NOTIONAL.items()},
        "currency": dict(CURRENCY),
        "cost_bps": {k: str(v) for k, v in COST_BPS.items()},
        "whole_unit_markets": sorted(WHOLE_UNIT_MARKETS),
        "crypto_qty_step": str(CRYPTO_QTY_STEP),
        "supported_sessions": {k: sorted(v) for k, v in SUPPORTED_SESSIONS.items()},
        "quote_max_delay_seconds": int(QUOTE_MAX_DELAY.total_seconds()),
        "session_exit_before_close_seconds": int(
            SESSION_EXIT_BEFORE_CLOSE.total_seconds()
        ),
        "detection_horizons": list(DETECTION_HORIZONS),
        "detection_horizon_minutes": dict(DETECTION_HORIZON_MINUTES),
        "run_horizons": {k: list(v) for k, v in RUN_HORIZONS.items()},
        "holdings_stale_after_seconds": int(HOLDINGS_STALE_AFTER.total_seconds()),
    }


RULE_SHA256 = hashlib.sha256(
    json.dumps(_rule_payload(), sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def rules() -> dict[str, object]:
    return _rule_payload()


# ---- price score -----------------------------------------------------------


def price_score(
    row: Mapping,
    weights: Mapping,
    *,
    optional_factors: Sequence[str] = INTRADAY_PRICE_FACTORS,
) -> tuple[Fraction | None, str | None]:
    """Weighted mean of the stored price-factor percentiles of one stored row.

    ``row`` is a stored candidate (``payload.buy[i]`` of a scoring run or
    ``payload.candidate`` of a detection); ``weights`` maps a factor name to
    its stored rule (``{"weight": "1", ...}``). Returns the score or the
    closed reason it is unavailable.
    """
    factors = row.get("factors") or {}
    weighted = Fraction(0)
    total = Fraction(0)
    for name in (*CORE_PRICE_FACTORS, *optional_factors):
        factor = factors.get(name)
        percentile = factor.get("percentile") if isinstance(factor, Mapping) else None
        if percentile is None:
            if name in CORE_PRICE_FACTORS:
                return None, f"price_factor_missing:{name}"
            continue
        rule = weights.get(name)
        if not isinstance(rule, Mapping) or rule.get("weight") is None:
            if name in CORE_PRICE_FACTORS:
                return None, f"price_rule_missing:{name}"
            continue
        weight = Fraction(str(rule["weight"]))
        weighted += weight * Fraction(str(percentile))
        total += weight
    if not total:
        return None, "no_price_factors"
    return weighted / total, None


# ---- non-price inputs ------------------------------------------------------


@dataclass(frozen=True)
class NonPriceInput:
    family: str
    source: str
    source_id: str
    symbol: str
    published_at: datetime | None
    first_received_at: datetime | None
    revised_at: datetime | None  # latest provable change of the stored row
    relevance: str  # direct | confirmed | pending | excluded
    relevance_judged_at: datetime | None = None
    # Earliest and latest possible publish instants when only a date is known.
    published_range: tuple[datetime, datetime] | None = None
    # ``unproven`` or ``rewritten_after_cutoff`` when the decision-time version of
    # a stored row cannot be shown (retro_v1 point-in-time rules); None otherwise.
    version_state: str | None = None

    def evidence(self) -> dict[str, object]:
        return {
            "family": self.family,
            "source": self.source,
            "source_id": self.source_id,
            "published_at": _iso(self.published_at),
            "published_range": None
            if self.published_range is None
            else [value.isoformat() for value in self.published_range],
            "first_received_at": _iso(self.first_received_at),
            "revised_at": _iso(self.revised_at),
            "relevance": self.relevance,
            "relevance_judged_at": _iso(self.relevance_judged_at),
            "version_state": self.version_state,
        }


def classify_input(
    item: NonPriceInput, *, decision: datetime, window_start: datetime
) -> str | None:
    """Closed state of one input at ``decision``; None when outside the window.

    The window is ``(window_start, decision]`` on the published time. An input
    whose published time is unknown is not dropped: we cannot prove it is
    outside the window, so it is ``release_time_unknown``.
    """
    if item.published_at is not None and (
        item.published_at > decision or item.published_at <= window_start
    ):
        return None
    if item.published_at is None:
        # Publishing precedes our receipt, so an early receipt or a dated range
        # can still place the input outside the window.
        if (
            item.first_received_at is not None
            and item.first_received_at <= window_start
        ):
            return None
        if item.published_range is not None and (
            item.published_range[0] > decision
            or item.published_range[1] <= window_start
        ):
            return None
    if item.first_received_at is not None and item.first_received_at > decision:
        return INPUT_RECEIVED_LATE
    if item.version_state == VERSION_REWRITTEN:
        return INPUT_REVISED
    if item.version_state is not None:
        return INPUT_VERSION_UNPROVEN
    if item.published_at is None:
        return INPUT_RELEASE_TIME_UNKNOWN
    if item.first_received_at is None:
        return INPUT_RECEIPT_UNKNOWN
    if item.revised_at is not None and item.revised_at > decision:
        return INPUT_REVISED
    if item.relevance == "direct":
        return INPUT_USABLE
    judged = (
        item.relevance_judged_at is not None and item.relevance_judged_at <= decision
    )
    if item.relevance == "confirmed" and judged:
        return INPUT_USABLE
    if item.relevance == "excluded" and judged:
        return INPUT_NOT_RELEVANT
    return INPUT_RELEVANCE_UNKNOWN


@dataclass(frozen=True)
class EventSummary:
    state: str
    counts: Mapping[str, int]
    family_states: Mapping[str, str]
    # Every in-window input with its closed state, usable or not, so the arm
    # assignment can be audited input by input.
    inputs: tuple[tuple[str, NonPriceInput], ...] = ()

    @property
    def usable(self) -> tuple[NonPriceInput, ...]:
        return tuple(item for state, item in self.inputs if state == INPUT_USABLE)

    def as_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "counts": dict(sorted(self.counts.items())),
            "family_states": dict(sorted(self.family_states.items())),
            "inputs": [
                {"state": state, **item.evidence()} for state, item in self.inputs
            ],
        }


def _state(states: Iterable[str], proven: bool) -> str:
    seen = set(states)
    if INPUT_USABLE in seen:
        return STATE_FOUND
    for state, members in _STATE_PRIORITY:
        if seen.intersection(members):
            return state
    return STATE_CHECKED_NONE if proven else STATE_NOT_COLLECTED


def summarize_inputs(
    items: Iterable[NonPriceInput],
    *,
    market: str,
    decision: datetime,
    window_start: datetime,
    proven_families: Iterable[str],
) -> EventSummary:
    """Per-symbol event state at ``decision`` over every family of the market.

    "checked, nothing found" needs every family of the market proven collected;
    an unproven family with no rows is ``not_collected``, never zero events.
    """
    families = MARKET_FAMILIES[market]
    proven = set(proven_families)
    by_family: dict[str, list[str]] = {family: [] for family in families}
    counts: dict[str, int] = {}
    classified: list[tuple[str, NonPriceInput]] = []
    for item in items:
        if item.family not in by_family:
            continue
        state = classify_input(item, decision=decision, window_start=window_start)
        if state is None:
            continue
        counts[state] = counts.get(state, 0) + 1
        by_family[item.family].append(state)
        classified.append((state, item))
    family_states = {
        family: _state(states, family in proven) for family, states in by_family.items()
    }
    values = set(family_states.values())
    if STATE_FOUND in values:
        overall = STATE_FOUND
    else:
        overall = next(
            (state for state, _ in _STATE_PRIORITY if state in values),
            STATE_CHECKED_NONE
            if values == {STATE_CHECKED_NONE}
            else STATE_NOT_COLLECTED,
        )
    classified.sort(
        key=lambda pair: (pair[1].family, pair[1].source, pair[1].source_id)
    )
    return EventSummary(overall, counts, family_states, tuple(classified))


def coverage_proven(
    partitions: Sequence[Mapping], *, days: Sequence, decision: datetime
) -> bool:
    """True when every day has a succeeded partition provably finished in time.

    ``partitions`` rows carry ``partition_date``, ``status`` and ``finished_at``.
    Earlier days need a finish at or before the decision; the decision day
    needs one inside ``[decision - COVERAGE_MAX_GAP, decision]``, else the
    interval after the last run is uncovered.
    """
    if not days:
        return False
    last = max(days)
    for day in days:
        ok = False
        for row in partitions:
            if row["partition_date"] != day or row["status"] != "succeeded":
                continue
            finished = row.get("finished_at")
            if finished is None or finished > decision:
                continue
            if day != last or finished >= decision - COVERAGE_MAX_GAP:
                ok = True
                break
        if not ok:
            return False
    return True


# ---- decisions and arms ----------------------------------------------------


@dataclass(frozen=True)
class Decision:
    source: str
    group: str  # C is matched to B inside one group
    decision_key: str
    market: str
    session: str
    side: str
    symbol: str
    decision_at: datetime
    score: Fraction | None
    score_reason: str | None
    eligibility_reason: str | None  # None when eligible for every arm
    events: EventSummary
    stored_score: str | None = None
    row_kind: str | None = None


@dataclass(frozen=True)
class ArmChoice:
    entered: bool
    reason: str


def select_arms(group: Sequence[Decision]) -> dict[str, dict[str, ArmChoice]]:
    """Arm choices of one decision group, keyed by decision key then arm."""
    out: dict[str, dict[str, ArmChoice]] = {}
    scored: list[Decision] = []
    b_count = 0
    for item in group:
        if item.eligibility_reason is not None:
            choice = ArmChoice(False, item.eligibility_reason)
            out[item.decision_key] = dict.fromkeys(ARMS, choice)
            continue
        if item.score is None:
            choice = ArmChoice(False, item.score_reason or "price_score_unavailable")
            out[item.decision_key] = dict.fromkeys(ARMS, choice)
            continue
        scored.append(item)
        passes = item.score >= PRICE_SCORE_MIN
        a = ArmChoice(passes, "entered" if passes else "below_price_threshold")
        if not passes:
            b = ArmChoice(False, "below_price_threshold")
        elif item.events.state == STATE_FOUND:
            b = ArmChoice(True, "entered")
            b_count += 1
        else:
            b = ArmChoice(False, f"event_{item.events.state}")
        out[item.decision_key] = {ARM_A: a, ARM_B: b}
    ordered = sorted(scored, key=lambda item: (-item.score, item.symbol))
    for index, item in enumerate(ordered):
        entered = index < b_count
        out[item.decision_key][ARM_C] = ArmChoice(
            entered, "entered" if entered else "outside_matched_count"
        )
    return out


# ---- quotes and fills ------------------------------------------------------


@dataclass(frozen=True)
class QuoteTier:
    """A fill price and the quantity the quote proves at no worse a price."""

    price: Decimal
    available_quantity: Decimal | None  # None: the quote carries no size


@dataclass(frozen=True)
class Quote:
    tiers: tuple[QuoteTier, ...]  # best price first
    event_at: datetime
    received_at: datetime
    source: str

    def evidence(self) -> dict[str, object]:
        return {
            "tiers": [
                {
                    "price": str(tier.price),
                    "available_quantity": None
                    if tier.available_quantity is None
                    else str(tier.available_quantity),
                }
                for tier in self.tiers
            ],
            "event_at": self.event_at.isoformat(),
            "received_at": self.received_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class QuoteLookup:
    quote: Quote | None
    reason: str | None = None  # why no quote: no_quote, quote_source_unavailable…


def quantity_for(market: str, price: Decimal, cap: Decimal | None = None) -> Decimal:
    """Fixed-notional quantity at ``price`` (whole shares for equities).

    ``cap`` limits a sell to the quantity the confirmed holding shows.
    """
    raw = NOTIONAL[market] / price
    if cap is not None:
        raw = min(raw, cap)
    step = Decimal(1) if market in WHOLE_UNIT_MARKETS else CRYPTO_QTY_STEP
    return raw.quantize(step, rounding=ROUND_DOWN)


@dataclass(frozen=True)
class Fill:
    outcome: str
    reason: str | None
    price: Decimal | None = None
    quantity: Decimal | None = None


def fill(
    lookup: QuoteLookup,
    *,
    market: str,
    quantity: Decimal | None = None,
    cap: Decimal | None = None,
) -> Fill:
    """Fill against the next quote, tier by tier from the best price.

    ``quantity`` fixes the size (an exit); otherwise the size is the fixed
    notional at each tier's price, capped by ``cap``. A tier without size makes
    the fill unknown; no tier with enough size makes it unfilled.
    """
    quote = lookup.quote
    if quote is None or not quote.tiers:
        return Fill(OUT_FILL_UNKNOWN, lookup.reason or "no_quote")
    for tier in quote.tiers:
        if not tier.price.is_finite() or tier.price <= 0:
            return Fill(OUT_FILL_UNKNOWN, "quote_price_invalid")
        wanted = (
            quantity if quantity is not None else quantity_for(market, tier.price, cap)
        )
        if wanted <= 0:
            return Fill(OUT_UNFILLED, "notional_below_one_unit")
        if tier.available_quantity is None:
            return Fill(OUT_FILL_UNKNOWN, "quote_size_unknown")
        if tier.available_quantity >= wanted:
            return Fill(OUT_FILLED, None, tier.price, wanted)
    return Fill(OUT_UNFILLED, "quote_size_short")


@dataclass(frozen=True)
class AccessFacts:
    """Per decision facts that gate an entry before any quote is read."""

    cash: Decimal | None  # known cash in the market currency, None unknown
    permission: str = "not_recorded"  # granted | refused | not_recorded
    held_quantity: Decimal | None = None  # confirmed holding, sells only


@dataclass(frozen=True)
class Entry:
    outcome: str
    reason: str | None
    quote: Quote | None = None
    price: Decimal | None = None
    quantity: Decimal | None = None


def enter(decision: Decision, access: AccessFacts, lookup: QuoteLookup | None) -> Entry:
    """Entry outcome. ``lookup`` is the next ask (buy) or next bid (sell).

    A sell is sized to the fixed notional, capped by the confirmed holding.
    """
    if decision.session not in SUPPORTED_SESSIONS[decision.market]:
        return Entry(OUT_UNSUPPORTED_SESSION, decision.session)
    if access.permission == "refused":
        return Entry(OUT_PERMISSION_REFUSED, "permission_refused")
    if decision.side == "buy" and access.cash is not None and access.cash <= 0:
        return Entry(OUT_ZERO_FUNDS, "cash_zero")
    cap = None
    if decision.side == "sell":
        if access.held_quantity is None or access.held_quantity <= 0:
            return Entry(OUT_UNFILLED, "holding_quantity_unknown")
        cap = access.held_quantity
    if lookup is None:
        return Entry(OUT_FILL_UNKNOWN, "quote_not_requested")
    result = fill(lookup, market=decision.market, cap=cap)
    if result.outcome != OUT_FILLED:
        return Entry(result.outcome, result.reason)
    return Entry(OUT_FILLED, None, lookup.quote, result.price, result.quantity)


@dataclass(frozen=True)
class HorizonResult:
    horizon: str
    outcome: str
    reason: str | None
    exit_at: datetime | None
    exit_quote: Quote | None = None
    net_pnl: Decimal | None = None
    exit_price: Decimal | None = None

    @property
    def filled_at(self) -> datetime | None:
        """Frame time of the exit quote that filled, when measured."""
        return None if self.exit_quote is None else self.exit_quote.event_at


def leg_cost(market: str) -> Decimal:
    return COST_BPS[market] / Decimal(2) / Decimal(10_000)


def net_pnl(
    market: str, side: str, quantity: Decimal, entry: Decimal, exit: Decimal
) -> Decimal:
    """Net P&L after cost, in the market currency; every fill pays half the
    round-trip cost.

    buy:  bought at the entry ask, sold at the exit bid.
    sell: a held position sold at the entry bid instead of being held and sold
          at the exit bid; positive when selling avoided a fall.
    """
    cost = leg_cost(market)
    if side == "buy":
        return quantity * exit * (1 - cost) - quantity * entry * (1 + cost)
    return quantity * entry * (1 - cost) - quantity * exit * (1 - cost)


def close_horizon(
    decision: Decision,
    entry: Entry,
    horizon: str,
    *,
    exit_at: datetime | None,
    exit_reason: str | None,
    lookup: QuoteLookup | None,
    as_of: datetime,
) -> HorizonResult:
    """One horizon of a filled entry. ``lookup`` is the next bid after exit."""
    if exit_at is None:
        return HorizonResult(horizon, exit_reason or H_CALENDAR_UNKNOWN, None, None)
    if exit_at + QUOTE_MAX_DELAY > as_of:
        return HorizonResult(horizon, H_PENDING, None, exit_at)
    if lookup is None:
        return HorizonResult(
            horizon, H_EXIT_FILL_UNKNOWN, "quote_not_requested", exit_at
        )
    assert entry.price is not None and entry.quantity is not None
    result = fill(lookup, market=decision.market, quantity=entry.quantity)
    if result.outcome != OUT_FILLED or result.price is None:
        mapped = (
            H_EXIT_UNFILLED if result.outcome == OUT_UNFILLED else H_EXIT_FILL_UNKNOWN
        )
        return HorizonResult(horizon, mapped, result.reason, exit_at)
    pnl = net_pnl(
        decision.market, decision.side, entry.quantity, entry.price, result.price
    )
    return HorizonResult(
        horizon, H_MEASURED, None, exit_at, lookup.quote, pnl, result.price
    )


# ---- metrics ---------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    decision: Decision
    arm: str
    entry: Entry
    horizon: HorizonResult


@dataclass
class GroupMetrics:
    attempts: int = 0
    entry_outcomes: dict[str, int] = field(default_factory=dict)
    horizon_outcomes: dict[str, int] = field(default_factory=dict)
    pnls: list[tuple[datetime, datetime, str, Decimal]] = field(default_factory=list)


def max_drawdown(pnls: Sequence[Decimal]) -> Decimal:
    """Largest fall of the cumulative P&L from a running peak (peak starts at 0)."""
    peak = Decimal(0)
    level = Decimal(0)
    worst = Decimal(0)
    for value in pnls:
        level += value
        peak = max(peak, level)
        worst = max(worst, peak - level)
    return worst


def _ratio(numerator: int, denominator: int) -> str | None:
    if not denominator:
        return None
    return str((Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001")))


def summarize(trades: Iterable[Trade]) -> list[dict[str, object]]:
    """Per (source, market, session, side, horizon, arm) metrics.

    Every arm gets a row in every stratum any arm traded in, with zero attempts
    when it took none. ``losses_avoided`` and ``gains_missed`` compare an arm
    with arm A: over the A trades measured at that horizon that the arm did not
    take, the losses the arm avoided (as a positive amount) and the gains it
    missed. Drawdown follows the actual exit fill time.
    """
    groups: dict[tuple, GroupMetrics] = {}
    a_measured: dict[tuple, dict[str, Decimal]] = {}
    taken: dict[tuple, set[str]] = {}
    strata: set[tuple] = set()
    for trade in trades:
        d = trade.decision
        stratum = (
            d.source,
            d.market,
            d.session,
            d.row_kind or d.side,
            trade.horizon.horizon,
        )
        strata.add(stratum)
        key = (*stratum, trade.arm)
        metrics = groups.setdefault(key, GroupMetrics())
        metrics.attempts += 1
        metrics.entry_outcomes[trade.entry.outcome] = (
            metrics.entry_outcomes.get(trade.entry.outcome, 0) + 1
        )
        if trade.entry.outcome == OUT_FILLED:
            outcome = trade.horizon.outcome
            metrics.horizon_outcomes[outcome] = (
                metrics.horizon_outcomes.get(outcome, 0) + 1
            )
        taken.setdefault(key, set()).add(d.decision_key)
        pnl = trade.horizon.net_pnl
        if pnl is not None:
            order_at = trade.horizon.filled_at or trade.horizon.exit_at or d.decision_at
            metrics.pnls.append((order_at, d.decision_at, d.decision_key, pnl))
            if trade.arm == ARM_A:
                a_measured.setdefault(stratum, {})[d.decision_key] = pnl
    for stratum in strata:
        for arm in ARMS:
            groups.setdefault((*stratum, arm), GroupMetrics())
    out: list[dict[str, object]] = []
    for key in sorted(groups, key=lambda k: tuple(str(part) for part in k)):
        metrics = groups[key]
        source, market, session, side, horizon, arm = key
        ordered = [pnl for *_, pnl in sorted(metrics.pnls)]
        wins = sum(1 for pnl in ordered if pnl > 0)
        relative: dict[str, object] = {"losses_avoided": None, "gains_missed": None}
        if arm != ARM_A:
            skipped = {
                k: v
                for k, v in a_measured.get(key[:5], {}).items()
                if k not in taken.get(key, set())
            }
            relative = {
                "losses_avoided": str(
                    -sum((v for v in skipped.values() if v < 0), Decimal(0))
                ),
                "gains_missed": str(
                    sum((v for v in skipped.values() if v > 0), Decimal(0))
                ),
                "a_trades_skipped_measured": len(skipped),
            }
        out.append(
            {
                "source": source,
                "market": market,
                "session": session,
                "side": "buy" if side == "add_on" else side,
                **({"row_kind": side} if side == "add_on" else {}),
                "horizon": horizon,
                "arm": arm,
                "currency": CURRENCY[market],
                "attempts": metrics.attempts,
                "entry_outcomes": dict(sorted(metrics.entry_outcomes.items())),
                "horizon_outcomes": dict(sorted(metrics.horizon_outcomes.items())),
                "sample_count": len(ordered),
                "net_pnl": str(sum(ordered, Decimal(0))),
                "max_drawdown": str(max_drawdown(ordered)),
                "win_rate": _ratio(wins, len(ordered)),
                **relative,
            }
        )
    return out


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None

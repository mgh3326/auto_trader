"""hk 7360: pre-registered rules of the US premarket forward record (pure).

No database, network, clock or broker imports. Every number the recorder uses is
in this module, and ``RULE_SHA256`` pins them: each stored signal carries the
hash, so a changed rule can never be confused with the same rule re-run.

Decision slots (America/New_York wall clock, weekday XNYS sessions only):

* ``pre``      08:00 ET, segment ``US_PRE``      (premarket, before the open)
* ``regular``  09:35 ET, segment ``US_REGULAR``  (five minutes into the session)
* ``post``     16:05 ET, segment ``US_POST``     (after the regular close)

Arms, all decided on the same candidate at the same decision time:

* ``A``  price-only: the price score clears ``THETA_PCT``.
* ``B``  price + event: the price score clears ``THETA_PCT`` AND at least one
  event is usable at the decision time (see ``usable_event``).
* ``C``  price-only with its own threshold, pre-set to match B's entry frequency.
  ``ARM_C_THRESHOLD_PCT`` is deliberately ``None`` until the operator calibrates
  it from the hk 7300 history. While it is ``None`` the arm is not recorded at
  all; the recorder never invents a threshold.

Price score: the signed percent change of the latest candidate mover row received
no later than the decision time (``change_rate``). Benzinga Pro and Benzinga
market-movers rows describe the post-event price reaction, so they are never
candidates, never scores and never entry inputs.

Outcomes use the same venue and the same session segment as the entry bar:
``5m``, ``30m``, ``120m`` (close of the bar ending at decision + h) and
``session_close`` (close of the last bar of the segment). A horizon that would
cross the segment end is ``window_crosses_session_end``, never a value.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
STRATEGY_VERSION = "us-premarket-forward-v1"

# ---- decision slots -------------------------------------------------------

SLOT_PRE = "pre"
SLOT_REGULAR = "regular"
SLOT_POST = "post"
SLOTS = (SLOT_PRE, SLOT_REGULAR, SLOT_POST)
SLOT_CLOCK_ET: Mapping[str, time] = {
    SLOT_PRE: time(8, 0),
    SLOT_REGULAR: time(9, 35),
    SLOT_POST: time(16, 5),
}
SLOT_SEGMENT: Mapping[str, str] = {
    SLOT_PRE: "US_PRE",
    SLOT_REGULAR: "US_REGULAR",
    SLOT_POST: "US_POST",
}
POST_SEGMENT_END_ET = time(20, 0)  # end of the US_POST window (research segment)
PREMARKET_SEGMENT_END_ET = time(9, 30)  # US_PRE ends at the regular open

# ---- arms and thresholds --------------------------------------------------

ARM_A = "A"
ARM_B = "B"
ARM_C = "C"
ARMS = (ARM_A, ARM_B, ARM_C)

THETA_PCT = Decimal("5.00")  # price-only entry: change_rate >= 5 percent (A and B)
# Pre-registered price threshold of arm C. Must be calibrated from the hk 7300
# history so that C's entry frequency matches B's. Until then arm C is not
# recorded (``arm_c_unconfigured``) rather than given an invented value.
ARM_C_THRESHOLD_PCT: Decimal | None = None

# ---- candidates -----------------------------------------------------------

BENZINGA_REACTION_SOURCES = frozenset({"benzinga_pro", "benzinga_market_movers"})
SCREENER_TOP_N = 30  # screener rows kept per session, by daily turnover

SCORE_SOURCE_MOMENTUM = "momentum"
SCORE_SOURCE_SCREENER = "screener_prior_day"

# ---- events ----------------------------------------------------------------

EVENT_BENZINGA_EARNINGS = "benzinga_earnings"
EVENT_SEC_8K_2_02 = "sec_8k_2_02"
EVENT_PROVIDERS = (EVENT_BENZINGA_EARNINGS, EVENT_SEC_8K_2_02)
# Benzinga release clock, read in America/New_York (hk 7300 mapping, vendored).
BENZINGA_BMO_KNOWN_AT = time(7, 0)
BENZINGA_AMC_KNOWN_AT = time(16, 5)
EVENT_LOOKBACK_DAYS = 7  # provider rows considered: event_date in [day - N, day]
SEC_FORMS = ("8-K", "8-K/A")
SEC_ITEM_2_02 = "2.02"

# Events count when released after the previous regular close and before the
# decision time (the window (previous close, decision]).

# ---- entry and outcomes ----------------------------------------------------

ENTRY_MAX_BAR_AGE = timedelta(minutes=10)  # last completed bar must end this recently
HORIZON_MINUTES: Mapping[str, int] = {"5m": 5, "30m": 30, "120m": 120}
HORIZON_SESSION_CLOSE = "session_close"
HORIZONS = (*HORIZON_MINUTES, HORIZON_SESSION_CLOSE)
LABEL_GRACE = timedelta(minutes=15)  # wait this long after a horizon before judging
# A coverage-type unmeasured label (the exit bar is absent, the entry bar is absent)
# is written only this long after its horizon end, so a collector outage can
# recover and the label is retried until then. Structural reasons are immediate.
LABEL_FINAL_AFTER = timedelta(days=5)
# Inputs are settled only this long after the decision time: a record run earlier
# than this could miss rows committed after its read (see the record gate).
SETTLE_LAG = timedelta(minutes=20)

NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "auto_trader:us-premarket-forward")

REASON_ENTERED = "entered"
REASON_BELOW_THRESHOLD = "below_threshold"
REASON_NO_PRICE_SCORE = "no_price_score"
REASON_NO_USABLE_EVENT = "no_usable_event"

ENTRY_MEASURED = "measured"
ENTRY_NO_BAR = "no_recent_bar"
COVERAGE_REASONS = frozenset(
    {ENTRY_NO_BAR, "exit_bar_missing", "exit_price_zero", "entry_price_zero"}
)

# ---- pinned rule hash -------------------------------------------------------


def _rule_payload() -> dict[str, object]:
    return {
        "strategy_version": STRATEGY_VERSION,
        "slot_clock_et": {k: v.isoformat() for k, v in SLOT_CLOCK_ET.items()},
        "slot_segment": dict(SLOT_SEGMENT),
        "post_segment_end_et": POST_SEGMENT_END_ET.isoformat(),
        "premarket_segment_end_et": PREMARKET_SEGMENT_END_ET.isoformat(),
        "theta_pct": str(THETA_PCT),
        "arm_c_threshold_pct": None
        if ARM_C_THRESHOLD_PCT is None
        else str(ARM_C_THRESHOLD_PCT),
        "benzinga_reaction_sources": sorted(BENZINGA_REACTION_SOURCES),
        "screener_top_n": SCREENER_TOP_N,
        "event_providers": list(EVENT_PROVIDERS),
        "entry_max_bar_age_seconds": int(ENTRY_MAX_BAR_AGE.total_seconds()),
        "horizon_minutes": dict(HORIZON_MINUTES),
        "label_grace_seconds": int(LABEL_GRACE.total_seconds()),
        "label_final_after_seconds": int(LABEL_FINAL_AFTER.total_seconds()),
        "coverage_reasons": sorted(COVERAGE_REASONS),
        "benzinga_bmo_known_at": BENZINGA_BMO_KNOWN_AT.isoformat(),
        "benzinga_amc_known_at": BENZINGA_AMC_KNOWN_AT.isoformat(),
        "event_lookback_days": EVENT_LOOKBACK_DAYS,
        "sec_forms": list(SEC_FORMS),
        "sec_item_2_02": SEC_ITEM_2_02,
        "settle_lag_seconds": int(SETTLE_LAG.total_seconds()),
    }


RULE_SHA256 = hashlib.sha256(
    json.dumps(_rule_payload(), sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


# ---- time helpers ----------------------------------------------------------


def et_instant(day: date, clock: time) -> datetime:
    """UTC instant of the ET wall clock ``clock`` on ``day``."""
    return datetime.combine(day, clock, tzinfo=ET).astimezone(UTC)


def decision_at(day: date, slot: str) -> datetime:
    return et_instant(day, SLOT_CLOCK_ET[slot])


def signal_id(
    *, decision: datetime, symbol: str, arm: str, version: str = STRATEGY_VERSION
) -> uuid.UUID:
    """Stable per (strategy version, decision time, symbol, arm) identifier."""
    key = f"{version}|{decision.astimezone(UTC).isoformat()}|{symbol}|{arm}"
    return uuid.uuid5(NAMESPACE, key)


_CLOCK_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2}))?$")


def benzinga_release_instant(event_date: date, raw_time: object) -> datetime | None:
    """Release instant of a Benzinga earnings row, or None when not provable.

    Vendored from the hk 7300 mapping (``research.us_earnings_gap.events``), which
    the deployed image does not ship. ``bmo`` is 07:00 ET, ``amc`` 16:05 ET, a
    clock reading (``16:00:00``) is read as America/New_York, ``dmh`` and anything
    unreadable stay unknown. A test pins this to the hk 7300 function.
    """
    text = raw_time.strip().lower() if isinstance(raw_time, str) else ""
    if not text:
        return None
    if text == "bmo":
        return et_instant(event_date, BENZINGA_BMO_KNOWN_AT)
    if text == "amc":
        return et_instant(event_date, BENZINGA_AMC_KNOWN_AT)
    if text == "dmh":
        return None
    match = _CLOCK_RE.match(text)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    return et_instant(event_date, time(hour, minute, second))


def window_start_for(
    *, decision: datetime, previous_close: datetime, today_close: datetime | None
) -> datetime:
    """Start of the event window (window_start, decision].

    That is the regular close immediately preceding the decision: today's close once
    the decision is at or after it (the 16:05 ET post slot), else the previous
    session's close.
    """
    if today_close is not None and decision >= today_close:
        return today_close
    return previous_close


def segment_end(
    day: date,
    segment: str,
    *,
    regular_open: datetime | None,
    regular_close: datetime | None,
) -> datetime | None:
    """UTC end of a session segment on ``day``; None when it cannot be proven.

    ``US_PRE`` ends at the regular open, ``US_REGULAR`` at the XNYS close (early
    closes honored by the caller's calendar), ``US_POST`` at 20:00 ET.
    """
    if segment == "US_PRE":
        return regular_open
    if segment == "US_REGULAR":
        return regular_close
    if segment == "US_POST":
        return datetime.combine(day, POST_SEGMENT_END_ET, tzinfo=ET).astimezone(UTC)
    return None


# ---- candidate and event facts ---------------------------------------------


@dataclass(frozen=True)
class Candidate:
    symbol: str
    score_pct: Decimal | None
    score_source: str | None
    score_observed_at: datetime | None
    sources: tuple[str, ...]


@dataclass(frozen=True)
class EventFact:
    provider: str
    source_event_id: str
    symbol: str
    known_at: datetime | None  # provider release instant (UTC), None when unknown
    first_received_at: datetime | None  # our first receipt (UTC)
    revised_after_decision: bool  # a revision was observed after the decision time


def usable_event(
    fact: EventFact, *, decision: datetime, window_start: datetime
) -> str | None:
    """Closed reason the event is not usable at ``decision``, or None when usable.

    Usable needs: a provider release instant inside (window_start, decision],
    our first receipt at or before the decision, and no correction observed
    after the decision (the value a correction gives at decision time is then
    not reconstructible from the stored row, so it is not counted).
    """
    if fact.known_at is None:
        return "release_time_unknown"
    if fact.known_at > decision:
        return "released_after_decision"
    if fact.known_at <= window_start:
        return "released_before_window"
    if fact.first_received_at is None:
        return "receipt_unknown"
    if fact.first_received_at > decision:
        return "received_after_decision"
    if fact.revised_after_decision:
        return "revised_after_decision"
    return None


# ---- arm decisions ---------------------------------------------------------


@dataclass(frozen=True)
class ArmDecision:
    arm: str
    threshold_pct: Decimal
    entered: bool
    reason: str


@dataclass(frozen=True)
class CandidateDecision:
    arms: tuple[ArmDecision, ...]
    usable_event_facts: tuple[EventFact, ...]
    exclusion_counts: Mapping[str, int] = field(default_factory=dict)


def decide_candidate(
    candidate: Candidate,
    facts: Iterable[EventFact],
    *,
    decision: datetime,
    window_start: datetime,
) -> CandidateDecision:
    """Arm decisions for one candidate at one decision time (pure)."""
    usable: list[EventFact] = []
    exclusions: dict[str, int] = {}
    for fact in facts:
        if fact.symbol != candidate.symbol:
            continue
        reason = usable_event(fact, decision=decision, window_start=window_start)
        if reason is None:
            usable.append(fact)
        else:
            exclusions[reason] = exclusions.get(reason, 0) + 1

    score = candidate.score_pct
    arm_decisions: list[ArmDecision] = []
    if score is None:
        for arm, threshold in _arm_thresholds():
            arm_decisions.append(
                ArmDecision(arm, threshold, False, REASON_NO_PRICE_SCORE)
            )
    else:
        for arm, threshold in _arm_thresholds():
            price_passes = score >= threshold
            if arm == ARM_B:
                if not price_passes:
                    entered, reason = False, REASON_BELOW_THRESHOLD
                elif not usable:
                    entered, reason = False, REASON_NO_USABLE_EVENT
                else:
                    entered, reason = True, REASON_ENTERED
            else:
                entered = price_passes
                reason = REASON_ENTERED if price_passes else REASON_BELOW_THRESHOLD
            arm_decisions.append(ArmDecision(arm, threshold, entered, reason))
    return CandidateDecision(
        arms=tuple(arm_decisions),
        usable_event_facts=tuple(usable),
        exclusion_counts=exclusions,
    )


def _arm_thresholds() -> tuple[tuple[str, Decimal], ...]:
    """Arms that are recorded. C is absent while its threshold is unset."""
    out: list[tuple[str, Decimal]] = [(ARM_A, THETA_PCT), (ARM_B, THETA_PCT)]
    if ARM_C_THRESHOLD_PCT is not None:
        out.append((ARM_C, ARM_C_THRESHOLD_PCT))
    return tuple(out)


# ---- bars and outcomes -----------------------------------------------------


@dataclass(frozen=True)
class Bar:
    symbol: str
    start: datetime  # bar start, UTC
    venue: str
    segment: str
    close: Decimal
    retrieved_at: datetime


@dataclass(frozen=True)
class EntryBar:
    venue: str
    start: datetime
    close: Decimal


def select_entry_bar(
    bars: Iterable[Bar], *, decision: datetime, segment: str
) -> EntryBar | None:
    """Last completed bar of ``segment`` before ``decision`` that we had by then.

    A bar is completed when it ends at or before the decision time, is at most
    ``ENTRY_MAX_BAR_AGE`` old at the decision time, and its first receipt is
    no later than the decision time. Ties on the start time break by venue.
    """
    eligible = [
        b
        for b in bars
        if b.segment == segment
        and b.start + timedelta(minutes=1) <= decision
        and b.start + timedelta(minutes=1) >= decision - ENTRY_MAX_BAR_AGE
        and b.retrieved_at <= decision
        and b.close > 0
    ]
    if not eligible:
        return None
    latest = max(b.start for b in eligible)
    best = min((b for b in eligible if b.start == latest), key=lambda b: b.venue)
    return EntryBar(venue=best.venue, start=best.start, close=best.close)


def horizon_exit_start(
    *,
    decision: datetime,
    horizon: str,
    segment_end_at: datetime | None,
) -> tuple[datetime | None, str | None]:
    """Start of the exit bar for a horizon, or the closed reason it is missing."""
    if segment_end_at is None:
        return None, "calendar_unknown"
    if horizon == HORIZON_SESSION_CLOSE:
        end = segment_end_at
    else:
        end = decision + timedelta(minutes=HORIZON_MINUTES[horizon])
        if end > segment_end_at:
            return None, "window_crosses_session_end"
    return end - timedelta(minutes=1), None


@dataclass(frozen=True)
class Label:
    horizon: str
    status: str  # measured | unmeasured
    reason: str
    exit_bar_at: datetime | None
    exit_price: Decimal | None
    return_rate: Decimal | None


def compute_label(
    *,
    bars: Iterable[Bar],
    entry: EntryBar | None,
    segment: str,
    decision: datetime,
    horizon: str,
    segment_end_at: datetime | None,
) -> Label:
    """One outcome label from stored bars. Same venue and segment as the entry."""
    if entry is None:
        return Label(horizon, "unmeasured", ENTRY_NO_BAR, None, None, None)
    start, reason = horizon_exit_start(
        decision=decision, horizon=horizon, segment_end_at=segment_end_at
    )
    if start is None:
        return Label(horizon, "unmeasured", reason or "unknown", None, None, None)
    exit_bar = next(
        (
            b
            for b in bars
            if b.venue == entry.venue and b.segment == segment and b.start == start
        ),
        None,
    )
    if exit_bar is None:
        return Label(horizon, "unmeasured", "exit_bar_missing", None, None, None)
    if entry.close <= 0:
        return Label(horizon, "unmeasured", "entry_price_zero", None, None, None)
    if exit_bar.close <= 0:
        # Same guard as the entry: a zero exit would violate the measured CHECK
        # (exit_price > 0) and roll back the whole label pass.
        return Label(horizon, "unmeasured", "exit_price_zero", None, None, None)
    return Label(
        horizon=horizon,
        status="measured",
        reason="measured",
        exit_bar_at=exit_bar.start,
        exit_price=exit_bar.close,
        return_rate=exit_bar.close / entry.close - Decimal(1),
    )

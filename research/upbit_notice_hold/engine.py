"""Pure, deterministic comparison engine for the hk 7316 research study.

The engine only consumes AT candidate, outcome, notice, and coverage records.
It never creates an entry signal or imports broker/runtime modules.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

MARKET_ALERT_RISK = frozenset({"warning", "caution"})


@dataclass(frozen=True)
class Notice:
    # Both fields use the base currency from upbit_symbol_universe, so notice
    # tickers join candidates without guessing on market names.
    symbol: str
    kind: str
    provider_at: datetime
    first_received_at: datetime
    source: str
    source_event_id: str
    revision_observed_at: datetime | None = None

    @property
    def available_at(self) -> datetime:
        """Receipt time for this version: revision receipt or initial receipt."""
        return self.revision_observed_at or self.first_received_at


@dataclass(frozen=True)
class CoverageWindow:
    """A complete collection interval with a known baseline, represented as [start, end)."""

    start_at: datetime
    end_at: datetime


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    symbol: str
    decision_at: datetime
    family: str
    config_id: str
    net_return: Decimal | None
    horizon_bars: int
    disposition: str = "signal"
    matched_price_control: bool | None = None
    market_event_state: str | None = None
    market_event_observed_at: datetime | None = None
    preseen_spike: bool = False


@dataclass(frozen=True)
class ClassifiedCandidate:
    candidate: Candidate
    notice_state: str
    notice_kind: str | None
    hold_reason: str | None
    eligible_for_comparison: bool


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC)


def classify_notice_state(
    *,
    symbol: str,
    decision_at: datetime,
    collector_start_at: datetime,
    notices: Iterable[Notice],
    coverage_windows: Iterable[CoverageWindow] = (),
    market_event_state: str | None = None,
    market_event_observed_at: datetime | None = None,
) -> tuple[str, str | None, str | None]:
    """Return (state, active notice kind, hold reason) using only known evidence.

    A notice is usable only when both provider time and our first receipt are no
    later than the decision. Before collector start the state is explicitly
    ``not_yet_collected``. A lack of an active notice is ``no_notice`` only
    inside a completed collection interval; the collector start alone never
    proves coverage.
    """
    decision = _utc(decision_at)
    start = _utc(collector_start_at)
    if decision < start:
        return "not_yet_collected", None, None
    covered = any(
        _utc(window.start_at) <= decision < _utc(window.end_at)
        for window in coverage_windows
    )
    if not covered:
        if market_event_state is None:
            return "not_collected", None, None
        state = market_event_state.strip().lower()
        observed = market_event_observed_at
        if state in {"unknown", "stale"} or observed is None:
            return "unknown", None, None
        obs = _utc(observed)
        if obs > decision or decision - obs > timedelta(minutes=30):
            return "unknown", None, None
        if state in MARKET_ALERT_RISK or state.startswith("caution:"):
            alert_kind = "caution" if state.startswith("caution:") else state
            return (
                "active_notice",
                f"market_event_{alert_kind}",
                f"market_event:{state}",
            )
        return "not_collected", None, None

    known_by_identity: dict[tuple[str, str, str], Notice] = {}
    for event in notices:
        if (
            event.symbol != symbol
            or _utc(event.provider_at) > decision
            or _utc(event.available_at) > decision
        ):
            continue
        identity = (event.source, event.source_event_id, event.symbol)
        previous = known_by_identity.get(identity)
        if previous is None or (_utc(event.available_at), _utc(event.provider_at)) > (
            _utc(previous.available_at),
            _utc(previous.provider_at),
        ):
            known_by_identity[identity] = event
        elif (
            previous is not None
            and (_utc(event.available_at), _utc(event.provider_at))
            == (_utc(previous.available_at), _utc(previous.provider_at))
            and event.kind != previous.kind
        ):
            raise ValueError("ambiguous notice revisions share the same effective time")
    known = list(known_by_identity.values())
    known.sort(
        key=lambda item: (
            _utc(item.provider_at),
            _utc(item.available_at),
            item.source,
            item.source_event_id,
        )
    )

    active: set[str] = set()
    for event in known:
        if event.kind == "warning_designation":
            active.add("warning_designation")
        elif event.kind == "warning_release":
            active.discard("warning_designation")
        elif event.kind == "deposit_withdrawal_suspend":
            active.add("deposit_withdrawal_suspend")
        elif event.kind == "deposit_withdrawal_resume":
            active.discard("deposit_withdrawal_suspend")
        elif event.kind == "delisting":
            active.add("delisting")

    active_kind = next(
        (
            kind
            for kind in (
                "delisting",
                "deposit_withdrawal_suspend",
                "warning_designation",
            )
            if kind in active
        ),
        None,
    )
    if active_kind is not None:
        return "active_notice", active_kind, f"notice:{active_kind}"

    if market_event_state is not None:
        state = market_event_state.strip().lower()
        observed = market_event_observed_at
        if state in {"unknown", "stale"} or observed is None:
            return "unknown", None, None
        obs = _utc(observed)
        if obs > decision or decision - obs > timedelta(minutes=30):
            return "unknown", None, None
        if state in MARKET_ALERT_RISK or state.startswith("caution:"):
            alert_kind = "caution" if state.startswith("caution:") else state
            return (
                "active_notice",
                f"market_event_{alert_kind}",
                f"market_event:{state}",
            )

    return ("no_notice", None, None) if covered else ("not_collected", None, None)


def classify_candidates(
    candidates: Iterable[Candidate],
    notices: Iterable[Notice],
    *,
    collector_start_at: datetime,
    coverage_windows: Iterable[CoverageWindow] = (),
) -> list[ClassifiedCandidate]:
    notice_rows = tuple(notices)
    coverage = tuple(coverage_windows)
    result: list[ClassifiedCandidate] = []
    for candidate in candidates:
        state, kind, reason = classify_notice_state(
            symbol=candidate.symbol,
            decision_at=candidate.decision_at,
            collector_start_at=collector_start_at,
            notices=notice_rows,
            coverage_windows=coverage,
            market_event_state=candidate.market_event_state,
            market_event_observed_at=candidate.market_event_observed_at,
        )
        eligible = state in {"active_notice", "no_notice"}
        result.append(ClassifiedCandidate(candidate, state, kind, reason, eligible))
    return result


def evaluate(
    candidates: Iterable[Candidate],
    notices: Iterable[Notice],
    *,
    collector_start_at: datetime,
    coverage_windows: Iterable[CoverageWindow] = (),
) -> dict[str, object]:
    """Evaluate A/B/C/cash over one common candidate population and outcomes.

    A is the existing price signal. B holds only the same A candidates with
    known active risk evidence. C uses an already supplied 6032 matched price
    control; the engine refuses to invent a matching rule. Uncollected/unknown
    rows are counted separately and excluded from scored comparisons.
    """
    classified = classify_candidates(
        candidates,
        notices,
        collector_start_at=collector_start_at,
        coverage_windows=coverage_windows,
    )
    signal_rows = [row for row in classified if row.candidate.disposition == "signal"]
    judged = [row for row in signal_rows if not row.candidate.preseen_spike]
    candidate_ids = [row.candidate.candidate_id for row in judged]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise ValueError("candidate_id values must be unique")
    study_shapes = {
        (row.candidate.family, row.candidate.config_id, row.candidate.horizon_bars)
        for row in judged
    }
    if len(study_shapes) > 1:
        raise ValueError("evaluate one family, config_id, and horizon at a time")
    scored = [
        row
        for row in judged
        if row.eligible_for_comparison and row.candidate.net_return is not None
    ]
    if any(
        row.candidate.net_return is not None
        and row.candidate.matched_price_control is None
        for row in judged
    ):
        raise ValueError(
            "each signal candidate requires a pre-registered matched_price_control value"
        )

    counts: dict[str, int] = defaultdict(int)
    for row in judged:
        counts[row.notice_state] += 1
    coverage = {
        "candidate_counts_by_state": dict(sorted(counts.items())),
        "judged_candidates": len(judged),
        "scored_candidates": len(scored),
        "excluded_unknown_or_uncollected": len(judged) - len(scored),
        "non_signal_excluded": len(classified) - len(signal_rows),
        "pending_outcome_excluded": sum(
            row.candidate.net_return is None for row in judged
        ),
        "preseen_spike_excluded": sum(
            row.candidate.preseen_spike for row in signal_rows
        ),
    }
    if (
        coverage["scored_candidates"] + coverage["excluded_unknown_or_uncollected"]
        != coverage["judged_candidates"]
    ):
        raise AssertionError(
            "scored and excluded candidate counts must equal judged count"
        )

    if not scored:
        return {
            "status": "insufficient_evidence",
            "reason": "no_scored_candidates",
            "coverage": coverage,
            "assumptions": [
                "same existing candidates and exits across arms",
                "returns must already include registered costs",
                "no notice is asserted only inside the caller's declared collector coverage",
                "C membership is supplied by a previously registered price-only control",
            ],
        }
    a_rows = scored
    b_rows = [row for row in scored if row.notice_state == "no_notice"]
    c_rows = [row for row in scored if row.candidate.matched_price_control]

    def arm(rows: list[ClassifiedCandidate]) -> dict[str, object]:
        values = [row.candidate.net_return for row in rows]
        assert all(value is not None for value in values)
        returns = [value for value in values if value is not None]
        candidate_days = {_utc(row.candidate.decision_at).date() for row in scored}
        entry_days = {_utc(row.candidate.decision_at).date() for row in rows}
        return {
            "entries": len(rows),
            "net_return_sum": str(sum(returns, Decimal("0"))),
            "net_return_mean": str(sum(returns, Decimal("0")) / len(returns))
            if returns
            else None,
            "non_entry_utc_days": len(candidate_days - entry_days),
        }

    active = [row for row in scored if row.notice_state == "active_notice"]
    avoided = [
        row.candidate.net_return
        for row in active
        if row.candidate.net_return is not None and row.candidate.net_return < 0
    ]
    missed = [
        row.candidate.net_return
        for row in active
        if row.candidate.net_return is not None and row.candidate.net_return > 0
    ]
    return {
        "status": "scored",
        "arms": {
            "A_price_only": arm(a_rows),
            "B_price_plus_notice_hold": arm(b_rows),
            "C_matched_price_filter": arm(c_rows),
            "cash": {"entries": 0, "net_return_sum": "0", "net_return_mean": None},
        },
        "hold_effect": {
            "held_candidates": len(active),
            "losses_avoided": str(-sum(avoided, Decimal("0"))),
            "gains_missed": str(sum(missed, Decimal("0"))),
            "net_of_missed_gains": str(
                -sum(avoided, Decimal("0")) - sum(missed, Decimal("0"))
            ),
        },
        "coverage": coverage,
        "assumptions": [
            "same existing candidates and exits across arms",
            "returns must already include registered costs",
            "no notice is asserted only inside the caller's declared collector coverage",
            "C membership is supplied by a previously registered price-only control",
        ],
    }

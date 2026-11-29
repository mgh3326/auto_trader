"""Provider speed and coverage table: Benzinga vs SEC 8-K item 2.02 (pure).

Kept separate from the alpha results on purpose. It scores how each source
describes the same releases, not whether trading on them pays.

Matching is one-to-one per symbol: each Benzinga event takes the nearest
unmatched SEC filing within `MATCH_DAY_TOLERANCE` ET days.

Lead is reported as a lower bound. Benzinga's true knowledge time K is at or
before `first_seen_at` F, so `SEC_accept - F` never exceeds the real lead
`SEC_accept - K`. A positive value proves Benzinga had the event before SEC
accepted the filing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date
from statistics import median

from .constants import MATCH_DAY_TOLERANCE
from .events import EarningsEvent


def match_events(
    benzinga: Iterable[EarningsEvent], sec: Iterable[EarningsEvent]
) -> list[tuple[EarningsEvent, EarningsEvent]]:
    """One-to-one nearest-date matches per symbol."""
    sec_by_symbol: dict[str, list[EarningsEvent]] = {}
    for event in sec:
        if event.event_date is not None:
            sec_by_symbol.setdefault(event.symbol, []).append(event)
    pairs: list[tuple[EarningsEvent, EarningsEvent]] = []
    taken: set[tuple[str, str]] = set()
    for event in sorted(
        benzinga, key=lambda e: (e.symbol, e.event_date or date.min, e.provider_id)
    ):
        if event.event_date is None:
            continue
        best: EarningsEvent | None = None
        best_gap: int | None = None
        for candidate in sec_by_symbol.get(event.symbol, []):
            if (
                candidate.symbol,
                candidate.provider_id,
            ) in taken or candidate.event_date is None:
                continue
            gap = abs((candidate.event_date - event.event_date).days)
            if gap > MATCH_DAY_TOLERANCE:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = candidate, gap
        if best is not None:
            taken.add((best.symbol, best.provider_id))
            pairs.append((event, best))
    return pairs


def score_providers(
    benzinga: list[EarningsEvent],
    sec: list[EarningsEvent],
    session_of: Callable[[EarningsEvent], tuple[date | None, str | None]],
) -> dict[str, object]:
    """Coverage, agreement, lead and usability per provider."""
    pairs = match_events(benzinga, sec)
    matched_bz = {bz.provider_id for bz, _ in pairs}
    matched_sec = {s.provider_id for _, s in pairs}

    exact_date = sum(1 for bz, s in pairs if bz.event_date == s.event_date)
    comparable = [
        (bz, s)
        for bz, s in pairs
        if bz.time_class != "unknown" and s.time_class != "unknown"
    ]
    time_agree = sum(1 for bz, s in comparable if bz.time_class == s.time_class)
    crosstab: dict[str, int] = {}
    for bz, s in comparable:
        key = f"benzinga={bz.time_class}|sec={s.time_class}"
        crosstab[key] = crosstab.get(key, 0) + 1

    leads = [
        (s.known_at - bz.first_seen_at).total_seconds()
        for bz, s in pairs
        if bz.first_seen_at is not None and s.known_at is not None
    ]
    lead_sign = {
        "n": len(leads),
        "median_seconds_sec_accept_minus_benzinga_first_seen": median(leads)
        if leads
        else None,
        "share_benzinga_first_seen_before_sec_accept": (
            sum(1 for v in leads if v > 0) / len(leads) if leads else None
        ),
    }

    def usability(events: list[EarningsEvent]) -> dict[str, object]:
        reasons: dict[str, int] = {}
        mapped = 0
        for event in events:
            session, reason = session_of(event)
            if session is not None:
                mapped += 1
            else:
                key = reason or event.reason or "unknown"
                reasons[key] = reasons.get(key, 0) + 1
        return {
            "events": len(events),
            "mapped_to_gap_session": mapped,
            "unmapped_reasons": dict(sorted(reasons.items())),
        }

    bz_revised = sum(1 for e in benzinga if e.revisions > 0)
    return {
        "coverage": {
            "benzinga_events": len(benzinga),
            "sec_events": len(sec),
            "matched_pairs": len(pairs),
            "benzinga_only": len(benzinga) - len(matched_bz),
            "sec_only": len(sec) - len(matched_sec),
            "benzinga_match_rate": len(matched_bz) / len(benzinga)
            if benzinga
            else None,
            "sec_match_rate": len(matched_sec) / len(sec) if sec else None,
        },
        "agreement_on_matched_pairs": {
            "exact_event_date_share": exact_date / len(pairs) if pairs else None,
            "time_class_comparable": len(comparable),
            "time_class_agreement_share": time_agree / len(comparable)
            if comparable
            else None,
            "time_class_crosstab": dict(sorted(crosstab.items())),
        },
        "lead_lower_bound": lead_sign,
        "revisions": {
            "benzinga_events_with_revisions": bz_revised,
            "benzinga_revision_share": bz_revised / len(benzinga) if benzinga else None,
            "sec_revisions": "not applicable: accepted filings are immutable",
        },
        "usability_for_gap_sessions": {
            "benzinga": usability(benzinga),
            "sec": usability(sec),
        },
    }

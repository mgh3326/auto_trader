"""hk 6145: coverage / latency math for the session minute tables (pure).

Per symbol x venue x session_segment for one session date:

* ``rows``              — distinct stored minutes
* ``expected_minutes``  — minutes of that segment that were already closed at ``as_of``
* ``missing_minutes``   — expected minutes with no stored row
* ``value_null`` / ``value_null_ratio`` — stored minutes whose KR ``value`` is NULL
  (not provable from the cumulative KIS value; a cagg SUM over them is partial)
* ``latency_p50/p95_s`` — ``retrieved_at - (time_utc + 1 min)`` in seconds

The expected set comes from ``session_segment_of`` itself, so the diagnostic
and the collector can never disagree about where a segment begins or ends.
Backfilled rows are excluded by the caller's SQL (``is_backfill_batch``): their
``retrieved_at`` is a promotion time, not a first receipt.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.services.research_candles.session_minutes_collector import (
    BAR,
    CLOSE_GRACE,
)
from app.services.research_candles.session_segment import (
    KR_VENUES,
    UNKNOWN,
    session_segment_of,
    us_session_date,
)

_KST = ZoneInfo("Asia/Seoul")
_ET = ZoneInfo("America/New_York")

#: batch ids that are not a first receipt (promotion from public, explicit backfill).
BACKFILL_BATCH_LIKE = ("%backfill%", "promote-%")


def is_backfill_batch(batch_id: str) -> bool:
    lowered = batch_id.lower()
    return "backfill" in lowered or lowered.startswith("promote-")


@dataclass(frozen=True, slots=True)
class StoredMinute:
    symbol: str
    venue: str
    session_segment: str
    time_utc: datetime
    retrieved_at: datetime
    value_is_null: bool = False
    revised_at: datetime | None = None
    batch_id: str | None = None


# ----------------------------------------------------------- run timeline (8200)

#: The collector runs on a 5-minute DAG cadence (``deploy/dagu/at-session-minutes``).
RUN_CADENCE = timedelta(minutes=5)
#: Jitter allowed before a later start counts as a missed slot.
RUN_TOLERANCE = timedelta(seconds=60)
#: ``session-minutes-<market>-<UTC start>-<8 hex>`` for kr/us tables; the futures
#: collector writes the same shape without a market label (its table is the market).
_RUN_BATCH = re.compile(
    r"^session-minutes-(?:(?P<label>kr|us)-)?(?P<start>\d{8}T\d{6}Z)-[0-9a-f]{8}$"
)

LAG_ON_TIME = "on_time"
LAG_LATE_IN_RUN = "late_in_run"
LAG_AFTER_MISSED_RUN = "after_missed_run"
LAG_UNCLASSIFIED = "unclassified"
LAG_CLASSES = (LAG_ON_TIME, LAG_LATE_IN_RUN, LAG_AFTER_MISSED_RUN, LAG_UNCLASSIFIED)

#: Listed bars beyond this count are summarised, not enumerated.
BAR_LAG_LIMIT = 200


def parse_run_start(batch_id: str | None, market: str) -> datetime | None:
    """UTC start of a scheduled session-minutes run of ``market``, else ``None``.

    Other writers (fillwire, backfill, promotion, on-demand reads of another market)
    are not runs of this collector: they neither open a timeline slot nor count as
    a gap, and their bars are never classified against it.
    """
    if not batch_id:
        return None
    match = _RUN_BATCH.match(batch_id)
    if match is None:
        return None
    label = match.group("label")
    if label is None:
        if market != "futures":
            return None
    elif label != market:
        return None
    return datetime.strptime(match.group("start"), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class RunGap:
    after_run: datetime
    before_run: datetime
    missing_runs: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class RunTimeline:
    """The observed collector runs of one session date and the gaps between them.

    ``slots`` lists every cadence slot between the first and the last observed run,
    observed or missing. Gaps are only assessed between two observed runs: a run
    that stored no row for this date is indistinguishable from a missing one, so the
    report says "no stored row with this run prefix" rather than "run lost".
    """

    observed: tuple[datetime, ...]
    slots: tuple[tuple[datetime, bool], ...]
    gaps: tuple[RunGap, ...]
    foreign_batches: int


def build_run_timeline(batch_ids: Iterable[str | None], market: str) -> RunTimeline:
    starts: set[datetime] = set()
    foreign: set[str] = set()
    for batch_id in batch_ids:
        if batch_id is None:
            continue
        start = parse_run_start(batch_id, market)
        if start is None:
            foreign.add(batch_id)
        else:
            starts.add(start)
    observed = tuple(sorted(starts))
    gaps: list[RunGap] = []
    slots: list[tuple[datetime, bool]] = [(start, True) for start in observed]
    for previous, following in zip(observed, observed[1:], strict=False):
        missing: list[datetime] = []
        index = 1
        while previous + RUN_CADENCE * index < following - RUN_TOLERANCE:
            missing.append(previous + RUN_CADENCE * index)
            index += 1
        if missing:
            gaps.append(RunGap(previous, following, tuple(missing)))
            slots.extend((slot, False) for slot in missing)
    slots.sort(key=lambda item: item[0])
    return RunTimeline(
        observed=observed,
        slots=tuple(slots),
        gaps=tuple(gaps),
        foreign_batches=len(foreign),
    )


def classify_bar_lag(
    bar_end: datetime, stored_run: datetime | None, timeline: RunTimeline
) -> tuple[str, str | None]:
    """Receipt class of one stored bar against the run timeline.

    ``first possible run`` is the first slot at or after the bar's close (less the
    10 s close grace the collector applies). The bar is:

    * ``on_time``          stored by that run;
    * ``after_missed_run`` stored by a later run, and a slot in between (including
                           the first possible one) has no run;
    * ``late_in_run``      stored by a later run with no lost slot in between: the
                           bar was not in its first run's fetch, but no run was lost;
    * ``unclassified``     with a closed reason (no timeline, another writer, no slot).
    """
    if not timeline.observed:
        return LAG_UNCLASSIFIED, "no_run_timeline"
    if stored_run is None:
        return LAG_UNCLASSIFIED, "other_writer_batch"
    threshold = bar_end - CLOSE_GRACE
    first = next((slot for slot, _ in timeline.slots if slot >= threshold), None)
    if first is None:
        return LAG_UNCLASSIFIED, "no_run_after_bar_close"
    if stored_run < first:
        return LAG_UNCLASSIFIED, "stored_before_first_slot"
    if stored_run == first:
        return LAG_ON_TIME, None
    lost = any(
        not observed and first <= slot < stored_run for slot, observed in timeline.slots
    )
    return (LAG_AFTER_MISSED_RUN, None) if lost else (LAG_LATE_IN_RUN, None)


def _day_minutes(market: str, session_date: date) -> list[datetime]:
    if market == "futures":
        # Day session only (hk 6148): no night TR is documented, so night minutes
        # are not expected (night rows, if any, are reported with expected 0).
        start = datetime.combine(session_date, time(8, 0), tzinfo=_KST)
        count = 9 * 60
    elif market == "kr":
        start = datetime.combine(session_date, time(7, 0), tzinfo=_KST)
        count = 14 * 60
    else:
        start = datetime.combine(
            session_date - timedelta(days=1), time(20, 0), tzinfo=_ET
        )
        count = 24 * 60
    first = start.astimezone(UTC)
    return [first + timedelta(minutes=i) for i in range(count)]


@lru_cache(maxsize=64)
def expected_minutes_by_segment(
    market: str, venue: str, session_date: date
) -> dict[str, frozenset[datetime]]:
    """Every minute start of the session date, grouped by its (non-UNKNOWN) segment."""
    grouped: dict[str, set[datetime]] = defaultdict(set)
    for minute in _day_minutes(market, session_date):
        if market == "us" and us_session_date(minute) != session_date:
            continue
        segment = session_segment_of(market, venue, minute)
        if segment != UNKNOWN:
            grouped[segment].add(minute)
    return {segment: frozenset(minutes) for segment, minutes in grouped.items()}


def percentile(sorted_values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated percentile of an ascending list (``q`` in 0..1)."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = q * (len(sorted_values) - 1)
    low = int(position)
    high = min(low + 1, len(sorted_values) - 1)
    fraction = position - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * fraction


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


#: Closed reasons for a requested symbol that has no stored minute (hk 6299).
ZERO_ROW_REASONS = (
    "not_selected",
    "cut_by_budget",
    "fetch_error",
    "no_trades_reported",
)
#: hk 8200: a mover or an admitted screener pick offered the symbol that day, but no
#: collector run targeted, cut or failed it. Not ``not_selected`` (a source did offer it).
OFFERED_ZERO_ROW_REASON = "offered_unread"


@dataclass(frozen=True, slots=True)
class RunEvidence:
    """What one collector run (``collect_session_minutes`` JSON) says about symbols."""

    targeted: frozenset[str]
    cut: frozenset[str]
    error_symbols: frozenset[str]


def run_evidence_from_report(report: Mapping[str, object]) -> RunEvidence:
    """Read a collector run report; fails when the run did not list its targets.

    A ``dry_run`` report writes nothing and proves no read of the day: it gives no
    evidence at all (its target list is still validated).
    """
    targeted = report.get("targeted_symbols")
    cuts = report.get("targets_cuts") or []
    errors = report.get("error_details") or []
    if not isinstance(targeted, list):
        raise ValueError("run report has no targeted_symbols list")
    if not isinstance(cuts, list) or not isinstance(errors, list):
        raise ValueError("run report has malformed targets_cuts or error_details")
    if report.get("dry_run") is True:
        return RunEvidence(frozenset(), frozenset(), frozenset())
    return RunEvidence(
        targeted=frozenset(str(s) for s in targeted),
        cut=frozenset(
            str(item["symbol"])
            for item in cuts
            if isinstance(item, Mapping) and item.get("reason") == "budget_cut"
        ),
        error_symbols=frozenset(
            str(item["symbol"])
            for item in errors
            if isinstance(item, Mapping) and item.get("symbol")
        ),
    )


def classify_zero_row(
    symbol: str, runs: Sequence[RunEvidence], *, offered: bool = False
) -> str:
    """One of ``ZERO_ROW_REASONS`` (or ``OFFERED_ZERO_ROW_REASON``), by precedence:

    * an error on any run: a failed read is not proof of "no trades";
    * a budget cut on any run: the symbol was left out during the session, even if
      an earlier (e.g. pre-open) run targeted it and could not have stored rows for
      the date;
    * targeted on some run, never cut: it was requested and read, no minute stored;
    * a mover row or an admitted screener pick offered it that day but no run
      evidence accounts for it: ``offered_unread``;
    * otherwise no target source and no offer: ``not_selected``.
    """
    if any(symbol in run.error_symbols for run in runs):
        return "fetch_error"
    if any(symbol in run.cut for run in runs):
        return "cut_by_budget"
    if any(symbol in run.targeted for run in runs):
        return "no_trades_reported"
    if offered:
        return OFFERED_ZERO_ROW_REASON
    return "not_selected"


@dataclass(frozen=True, slots=True)
class EdgeRow:
    """One stored bar for the first/last check (hk 6322): bar START, no value."""

    symbol: str
    source: str
    venue: str
    session_segment: str
    time_utc: datetime


def first_last_report(
    rows: Iterable[EdgeRow], *, market: str, session_date: date
) -> dict[str, object]:
    """First and last stored bar per symbol x source x venue x segment.

    This is the check dots asks for ("첫 봉·마지막 봉"): for one session date, the
    earliest and the latest bar START of every group, with its KST rendering. Rows
    are not deduplicated across sources: a Toss row and a KIS row are two groups.
    """
    groups: dict[tuple[str, str, str, str], list[datetime]] = defaultdict(list)
    for row in rows:
        groups[(row.symbol, row.source, row.venue, row.session_segment)].append(
            row.time_utc
        )
    entries: list[dict[str, object]] = []
    for (symbol, source, venue, segment), stamps in sorted(groups.items()):
        first, last = min(stamps), max(stamps)
        entries.append(
            {
                "symbol": symbol,
                "source": source,
                "venue": venue,
                "session_segment": segment,
                "rows": len(stamps),
                "first_bar_start_utc": first.astimezone(UTC).isoformat(),
                "first_bar_start_kst": first.astimezone(_KST).isoformat(),
                "last_bar_start_utc": last.astimezone(UTC).isoformat(),
                "last_bar_start_kst": last.astimezone(_KST).isoformat(),
            }
        )
    return {
        "mode": "first_last",
        "market": market,
        "session_date": session_date.isoformat(),
        "bar_start_note": "time_utc is the bar START; Toss timestamps are bar ENDs",
        "entries": entries,
    }


def _kst(moment: datetime) -> str:
    return moment.astimezone(_KST).isoformat()


def _bar_lag_entry(
    row: StoredMinute,
    *,
    symbol: str,
    venue: str,
    segment: str,
    lag_class: str,
    reason: str | None,
    stored_run: datetime | None,
    timeline: RunTimeline,
) -> dict[str, object]:
    bar_end = row.time_utc + BAR
    first = next(
        (slot for slot, _ in timeline.slots if slot >= bar_end - CLOSE_GRACE), None
    )
    return {
        "symbol": symbol,
        "venue": venue,
        "session_segment": segment,
        "time_utc": row.time_utc.astimezone(UTC).isoformat(),
        "retrieved_at": row.retrieved_at.astimezone(UTC).isoformat(),
        "receipt_lag_s": _round((row.retrieved_at - bar_end).total_seconds()),
        "lag_class": lag_class,
        "lag_reason": reason,
        "first_possible_run_kst": None if first is None else _kst(first),
        "stored_run_kst": None if stored_run is None else _kst(stored_run),
    }


def coverage_report(
    rows: Iterable[StoredMinute],
    *,
    market: str,
    session_date: date,
    as_of: datetime,
    requested_symbols: Sequence[str] = (),
    run_evidence: Sequence[RunEvidence] | None = None,
    run_timeline: RunTimeline | None = None,
    offered_symbols: frozenset[str] | None = None,
) -> dict[str, object]:
    by_pair: dict[tuple[str, str], list[StoredMinute]] = defaultdict(list)
    for row in rows:
        by_pair[(row.symbol, row.venue)].append(row)

    entries: list[dict[str, object]] = []
    bar_lag: list[dict[str, object]] = []
    bar_lag_total = 0
    for (symbol, venue), stored in sorted(by_pair.items()):
        expected = expected_minutes_by_segment(market, venue, session_date)
        seen: dict[str, dict[datetime, StoredMinute]] = defaultdict(dict)
        for row in stored:
            seen[row.session_segment].setdefault(row.time_utc, row)
        for segment in sorted(set(expected) | set(seen)):
            lag_counts = dict.fromkeys(LAG_CLASSES, 0)
            closed_expected = {
                minute
                for minute in expected.get(segment, frozenset())
                if minute + BAR + CLOSE_GRACE <= as_of
            }
            present = seen.get(segment, {})
            latencies = sorted(
                (r.retrieved_at - (r.time_utc + BAR)).total_seconds()
                for r in present.values()
            )
            value_null = sum(1 for r in present.values() if r.value_is_null)
            entry: dict[str, object] = {
                "symbol": symbol,
                "venue": venue,
                "session_segment": segment,
                "rows": len(present),
                "value_null": value_null,
                "value_null_ratio": (
                    round(value_null / len(present), 4) if present else None
                ),
                "expected_minutes": len(closed_expected),
                "missing_minutes": len(closed_expected - set(present)),
                "latency_p50_s": _round(percentile(latencies, 0.5)),
                "latency_p95_s": _round(percentile(latencies, 0.95)),
            }
            if run_timeline is not None:
                for row in present.values():
                    stored_run = parse_run_start(row.batch_id, market)
                    lag_class, reason = classify_bar_lag(
                        row.time_utc + BAR, stored_run, run_timeline
                    )
                    lag_counts[lag_class] += 1
                    if lag_class == LAG_ON_TIME:
                        continue
                    bar_lag_total += 1
                    if len(bar_lag) < BAR_LAG_LIMIT:
                        bar_lag.append(
                            _bar_lag_entry(
                                row,
                                symbol=symbol,
                                venue=venue,
                                segment=segment,
                                lag_class=lag_class,
                                reason=reason,
                                stored_run=stored_run,
                                timeline=run_timeline,
                            )
                        )
                entry["lag_classes"] = dict(lag_counts)
            entries.append(entry)

    with_rows = {symbol for symbol, _ in by_pair}
    missing = sorted(set(requested_symbols) - with_rows)
    report: dict[str, object] = {
        "market": market,
        "session_date": session_date.isoformat(),
        "as_of": as_of.astimezone(UTC).isoformat(),
        "venues_expected": list(KR_VENUES) if market == "kr" else None,
        "night_collection": "unsupported" if market == "futures" else None,
        "entries": entries,
        "symbols_without_rows": missing,
    }
    if market == "kr":
        report["auction_revisions"] = [
            {
                "symbol": row.symbol,
                "venue": row.venue,
                "time_utc": row.time_utc.astimezone(UTC).isoformat(),
                "first_received_at": row.retrieved_at.astimezone(UTC).isoformat(),
                "revised_at": row.revised_at.astimezone(UTC).isoformat(),
            }
            for pair in sorted(by_pair)
            for row in sorted(by_pair[pair], key=lambda r: r.time_utc)
            if row.revised_at is not None
        ]
    if run_timeline is not None:
        report["run_timeline"] = _timeline_summary(run_timeline)
        report["bar_lag"] = bar_lag
        report["bar_lag_total"] = bar_lag_total
        report["bar_lag_truncated"] = bar_lag_total > len(bar_lag)
    if run_evidence is not None or offered_symbols is not None:
        runs = list(run_evidence or ())
        offered = offered_symbols or frozenset()
        report["requested_zero_row"] = {
            symbol: classify_zero_row(symbol, runs, offered=symbol in offered)
            for symbol in missing
        }
        if run_evidence is not None and offered_symbols is not None:
            basis = "runs_and_db"
        elif run_evidence is not None:
            basis = "runs_only"
        else:
            basis = "db_only"
        report["zero_row_basis"] = basis
    return report


def _timeline_summary(timeline: RunTimeline) -> dict[str, object]:
    return {
        "cadence_seconds": int(RUN_CADENCE.total_seconds()),
        "tolerance_seconds": int(RUN_TOLERANCE.total_seconds()),
        "observed_runs": len(timeline.observed),
        "first_run_kst": _kst(timeline.observed[0]) if timeline.observed else None,
        "last_run_kst": _kst(timeline.observed[-1]) if timeline.observed else None,
        "foreign_batches": timeline.foreign_batches,
        "run_gaps": [
            {
                "after_run_kst": _kst(gap.after_run),
                "before_run_kst": _kst(gap.before_run),
                "missing_runs": len(gap.missing_runs),
                "missing_window_start_kst": _kst(gap.missing_runs[0]),
                "missing_window_end_kst": _kst(gap.missing_runs[-1]),
            }
            for gap in timeline.gaps
        ],
        "evidence_note": (
            "a run that stored no row for this date is indistinguishable from a "
            "missing run; gaps are only assessed between two observed runs"
        ),
    }

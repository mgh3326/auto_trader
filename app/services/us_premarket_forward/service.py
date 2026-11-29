"""hk 7360: record and label passes of the US premarket forward record.

``record_slot`` plans the signal rows of one decision slot (one US session, one
of ``pre`` / ``regular`` / ``post``) and writes them only when ``commit`` is set.
``label_day`` writes the outcome labels of a session's recorded signals once each
horizon has matured. Both read the database through ``reader`` (SELECT only) and
compute with ``rules`` (pure). Neither places an order or touches a broker.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
    regular_session_bounds,
)
from app.services.us_premarket_forward import reader, rules, writer

MARKET = "us"


def _refused(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "refused", "reason": reason, **extra}


def _skipped(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "skipped", "reason": reason, **extra}


def _score_for(
    symbol: str,
    momentum: list[reader.MomentumRow],
    screener: list[reader.ScreenerRow],
) -> tuple[Decimal | None, str | None, datetime | None]:
    """Latest price-only score for a symbol: momentum first, else screener."""
    candidates = [
        row for row in momentum if row.symbol == symbol and row.change_rate is not None
    ]
    # Deterministic: latest snapshot, then best rank, then source and value as the
    # final tie-breaks, so no row order can change the recorded score.
    best = max(
        candidates,
        key=lambda r: (r.snapshot_at, -r.rank, r.source, str(r.change_rate)),
        default=None,
    )
    if best is not None:
        return best.change_rate, rules.SCORE_SOURCE_MOMENTUM, best.snapshot_at
    for row in screener:
        if row.symbol == symbol and row.change_rate is not None:
            return row.change_rate, rules.SCORE_SOURCE_SCREENER, row.computed_at
    return None, None, None


def _event_ref(fact: rules.EventFact) -> dict[str, Any]:
    return {
        "provider": fact.provider,
        "source_event_id": fact.source_event_id,
        "known_at": fact.known_at,
        "first_received_at": fact.first_received_at,
    }


async def plan_slot(
    session: AsyncSession,
    *,
    day: date,
    slot: str,
    now: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Plan (read only) the signal rows of one decision slot.

    Returns the report and the insert parameters. Refusals and skips return an
    empty row list, so nothing can be written for them.
    """
    if slot not in rules.SLOTS:
        raise ValueError(f"unknown decision slot {slot!r}")
    if not is_trading_session(MARKET, day):
        return _skipped("not_trading_session", session_date=day.isoformat()), []

    decision = rules.decision_at(day, slot)
    if decision > now:
        return _refused("decision_in_future", decision_at=decision.isoformat()), []
    if now < decision + rules.SETTLE_LAG:
        # Rows committed after a run's read are invisible to it, and a signal is
        # frozen on first insert, so the inputs must have settled before recording.
        return _refused(
            "inputs_not_settled",
            decision_at=decision.isoformat(),
            settles_at=(decision + rules.SETTLE_LAG).isoformat(),
        ), []

    today = regular_session_bounds(MARKET, day)
    previous = previous_trading_session(MARKET, day)
    previous_bounds = (
        None if previous is None else regular_session_bounds(MARKET, previous)
    )
    if today is None or previous_bounds is None:
        return _refused("calendar_unknown", session_date=day.isoformat()), []

    segment = rules.SLOT_SEGMENT[slot]
    window_start = rules.window_start_for(
        decision=decision,
        previous_close=previous_bounds[1],
        today_close=today[1],
    )
    momentum = await reader.momentum_rows(session, day=day, decision=decision)
    screener = await reader.screener_rows(session, day=day, decision=decision)
    pool = reader.pool_symbols(momentum, screener)
    symbols = sorted(pool)

    facts = await reader.event_facts(
        session, symbols=symbols, day=day, decision=decision
    )
    bars = await reader.entry_bars(
        session, symbols=symbols, segment=segment, decision=decision
    )

    arm_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    exclusion_totals: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    entry_measured = 0
    recorded_arms: set[str] = set()
    for symbol in symbols:
        score, score_source, score_at = _score_for(symbol, momentum, screener)
        candidate = rules.Candidate(
            symbol=symbol,
            score_pct=score,
            score_source=score_source,
            score_observed_at=score_at,
            sources=tuple(pool[symbol]),
        )
        decided = rules.decide_candidate(
            candidate,
            facts,
            decision=decision,
            window_start=window_start,
        )
        exclusion_totals.update(decided.exclusion_counts)
        entry = rules.select_entry_bar(
            bars.get(symbol, []), decision=decision, segment=segment
        )
        if entry is not None:
            entry_measured += 1
        event_refs = [_event_ref(f) for f in decided.usable_event_facts]
        for arm in decided.arms:
            recorded_arms.add(arm.arm)
            arm_counts[
                f"{arm.arm}:entered" if arm.entered else f"{arm.arm}:not_entered"
            ] += 1
            reason_counts[f"{arm.arm}:{arm.reason}"] += 1
            rows.append(
                writer.signal_row(
                    signal=rules.signal_id(
                        decision=decision, symbol=symbol, arm=arm.arm
                    ),
                    strategy_version=rules.STRATEGY_VERSION,
                    rule_sha256=rules.RULE_SHA256,
                    session_date=day,
                    decision_slot=slot,
                    decision_at=decision,
                    session_segment=segment,
                    arm=arm.arm,
                    symbol=symbol,
                    score_pct=score,
                    score_source=score_source,
                    score_observed_at=score_at,
                    threshold_pct=arm.threshold_pct,
                    entered=arm.entered,
                    decision_reason=arm.reason,
                    event_refs=event_refs,
                    event_exclusions=dict(decided.exclusion_counts),
                    candidate_sources=list(candidate.sources),
                    entry_venue=None if entry is None else entry.venue,
                    entry_bar_at=None if entry is None else entry.start,
                    entry_price=None if entry is None else entry.close,
                    entry_reason=rules.ENTRY_MEASURED
                    if entry is not None
                    else rules.ENTRY_NO_BAR,
                )
            )

    arm_c_status = (
        "recorded"
        if rules.ARM_C in recorded_arms
        else "not_recorded:arm_c_unconfigured"
    )
    report: dict[str, Any] = {
        "status": "planned",
        "strategy_version": rules.STRATEGY_VERSION,
        "rule_sha256": rules.RULE_SHA256,
        "session_date": day.isoformat(),
        "decision_slot": slot,
        "decision_at": decision.isoformat(),
        "session_segment": segment,
        "window_start": window_start.isoformat(),
        "candidates": len(symbols),
        "entry_bars_found": entry_measured,
        "signal_rows": len(rows),
        "arm_c": arm_c_status,
        "arm_counts": dict(sorted(arm_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "event_exclusions": dict(sorted(exclusion_totals.items())),
        "dry_run": True,
        "written": 0,
    }
    return report, rows


async def record_slot(
    session: AsyncSession,
    *,
    day: date,
    slot: str,
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    """Plan a decision slot and, when ``commit``, insert its signal rows."""
    planned, rows = await plan_slot(session, day=day, slot=slot, now=now)
    if planned.get("status") != "planned":
        return planned
    if commit:
        planned["written"] = await writer.insert_signals(session, rows)
        planned["dry_run"] = False
    return planned


def _horizon_end(
    decision: datetime, horizon: str, segment_end_at: datetime | None
) -> datetime | None:
    if segment_end_at is None:
        return None
    if horizon == rules.HORIZON_SESSION_CLOSE:
        return segment_end_at
    return decision + timedelta(minutes=rules.HORIZON_MINUTES[horizon])


async def plan_labels(
    session: AsyncSession,
    *,
    day: date,
    now: datetime,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Label rows that are due for a session's recorded signals (read only)."""
    signals = await reader.recorded_signals(
        session, day=day, version=rules.STRATEGY_VERSION
    )
    done = await reader.labeled_horizons(
        session, day=day, version=rules.STRATEGY_VERSION
    )
    if not is_trading_session(MARKET, day):
        # No session, so no signal can exist: a skip, not a refusal.
        return [], {
            "status": "skipped",
            "reason": "not_trading_session",
            "session_date": day.isoformat(),
        }
    today = regular_session_bounds(MARKET, day)
    if today is None:
        return [], {"status": "refused", "reason": "calendar_unknown"}

    # Group by segment so one bar query covers one decision window per segment.
    by_segment: dict[str, list[reader.RecordedSignal]] = {}
    for signal in signals:
        by_segment.setdefault(signal.session_segment, []).append(signal)

    rows: list[dict[str, Any]] = []
    pending = 0
    outcome_counts: Counter[str] = Counter()
    for segment, group in sorted(by_segment.items()):
        seg_end = rules.segment_end(
            day, segment, regular_open=today[0], regular_close=today[1]
        )
        if seg_end is None:
            outcome_counts["unmeasured:calendar_unknown"] += len(group)
            continue
        earliest = min(s.decision_at for s in group)
        bars = await reader.label_bars(
            session,
            symbols=[s.symbol for s in group],
            segment=segment,
            start=earliest,
            end=seg_end,
        )
        for signal in group:
            entry = None
            if (
                signal.entry_venue
                and signal.entry_bar_at
                and signal.entry_price is not None
            ):
                entry = rules.EntryBar(
                    venue=signal.entry_venue,
                    start=signal.entry_bar_at,
                    close=signal.entry_price,
                )
            for horizon in rules.HORIZONS:
                if (signal.signal_id, horizon) in done:
                    continue
                end = _horizon_end(signal.decision_at, horizon, seg_end)
                if end is None or now < end + rules.LABEL_GRACE:
                    pending += 1
                    continue
                label = rules.compute_label(
                    bars=bars.get(signal.symbol, []),
                    entry=entry,
                    segment=segment,
                    decision=signal.decision_at,
                    horizon=horizon,
                    segment_end_at=seg_end,
                )
                if (
                    label.status == "unmeasured"
                    and label.reason in rules.COVERAGE_REASONS
                    and now < end + rules.LABEL_FINAL_AFTER
                ):
                    # A coverage gap may still recover (a collector outage): keep
                    # retrying and write nothing until the final window.
                    pending += 1
                    continue
                outcome_counts[f"{horizon}:{label.status}:{label.reason}"] += 1
                rows.append(
                    {
                        "signal_id": signal.signal_id,
                        "horizon": label.horizon,
                        "status": label.status,
                        "reason": label.reason,
                        "exit_bar_at": label.exit_bar_at,
                        "exit_price": label.exit_price,
                        "return_rate": label.return_rate,
                    }
                )
    summary = {
        "status": "planned",
        "session_date": day.isoformat(),
        "signals_recorded": len(signals),
        "labels_due": len(rows),
        "labels_pending": pending,
        "outcomes": dict(sorted(outcome_counts.items())),
    }
    return rows, summary


async def label_day(
    session: AsyncSession,
    *,
    day: date,
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    """Write the due outcome labels of a session when ``commit``; else report."""
    rows, summary = await plan_labels(session, day=day, now=now)
    if summary.get("status") != "planned":
        return summary
    if commit:
        summary["written"] = await writer.insert_labels(session, rows)
        summary["dry_run"] = False
    else:
        summary["written"] = 0
        summary["dry_run"] = True
    return summary


async def label_window(
    session: AsyncSession,
    *,
    end: date,
    days: int,
    now: datetime,
    commit: bool,
) -> dict[str, Any]:
    """Label the last ``days`` calendar dates ending at ``end`` (catch-up).

    Each date is an independent pass: labels already written are skipped, and a
    coverage gap waits for its final window, so repeating the window is safe.
    """
    summaries: list[dict[str, Any]] = []
    for offset in range(days):
        day = end - timedelta(days=offset)
        summaries.append(await label_day(session, day=day, now=now, commit=commit))
    return {
        "status": "planned",
        "window_end": end.isoformat(),
        "days": summaries,
        "dry_run": not commit,
        "written": sum(int(item.get("written", 0)) for item in summaries),
    }

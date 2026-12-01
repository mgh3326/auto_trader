"""Manual record-only orchestration over existing stored evidence."""

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.services.candidate_scoring import inputs as scoring_inputs
from app.services.intraday_events.detect import (
    Policy,
    attach_evidence,
    price_events,
)
from app.services.intraday_events.inputs import (
    read_bars,
    read_closes,
    read_evidence,
    with_book,
)
from app.services.intraday_events.model import KST, Event, fingerprint
from app.services.intraday_events.seal import apply_seals, read_seals
from app.services.intraday_events.store import (
    append_disclosure,
    append_event,
    append_revision,
    append_run,
    lock_scope,
    price_rows,
    retract_evidence,
)
from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.market_events.session_calendar import previous_trading_session

_SCOPE = "prospective"

_PICKS = text("""
    SELECT id, symbol, recorded_at FROM review.screener_pick_log
    WHERE market = 'kr' AND admission = 'admitted'
      AND recorded_at >= :day AND recorded_at <= :detected
    ORDER BY recorded_at, id
""")

_MOVERS = text("""
    SELECT id, symbol, greatest(snapshot_at, collected_at, created_at, updated_at) AS known_at
    FROM public.invest_momentum_event_snapshots
    WHERE market = 'kr' AND snapshot_at >= :day AND snapshot_at <= :detected
      AND collected_at <= :detected AND created_at <= :detected AND updated_at <= :detected
    ORDER BY known_at, id
""")

_WATCH = text("""
    SELECT symbol, version, recorded_at AS known_at, NOT removed AS active
    FROM public.operator_watchlist_history
    WHERE market = 'kr' AND recorded_at <= :detected AND recorded_at >= :day
    UNION ALL
    SELECT * FROM (
        SELECT DISTINCT ON (symbol) symbol, version, recorded_at, NOT removed
        FROM public.operator_watchlist_history
        WHERE market = 'kr' AND recorded_at < :day
        ORDER BY symbol, recorded_at DESC, version DESC
    ) AS seed
    ORDER BY known_at, version
""")

_HOLDINGS = text("""
    WITH eligible AS (
        SELECT kr.id, kr.account, kr.holdings, kr.reasons,
               greatest(kr.observed_at, kr.created_at, batch.observed_at) AS known_at
        FROM review.account_value_snapshots kr
        JOIN review.account_value_snapshots batch ON batch.account = kr.account
          AND batch.day = kr.day AND batch.market = 'account'
          AND batch.created_at = kr.created_at
        WHERE kr.market = 'kr'
          AND greatest(kr.observed_at, kr.created_at, batch.observed_at) <= :detected
    ), seed AS (
        SELECT DISTINCT ON (account) account, known_at, id
        FROM eligible
        WHERE known_at < :day AND NOT (reasons ?| ARRAY['holdings_completeness_unknown', 'invalid_broker_holding'])
        ORDER BY account, known_at DESC, id DESC
    )
    SELECT e.* FROM eligible e
    LEFT JOIN seed s USING (account)
    WHERE s.id IS NULL OR (e.known_at, e.id) >= (s.known_at, s.id)
    ORDER BY e.known_at, e.id
""")


def membership_intervals(rows) -> dict[str, list[tuple[datetime, datetime | None]]]:
    opened: dict[str, datetime] = {}
    intervals = defaultdict(list)
    for row in rows:
        symbol = to_db_symbol(row["symbol"])
        if row["active"]:
            opened.setdefault(symbol, row["known_at"])
        elif symbol in opened:
            intervals[symbol].append((opened.pop(symbol), row["known_at"]))
    for symbol, start in opened.items():
        intervals[symbol].append((start, None))
    return dict(intervals)


async def _universe(db: AsyncSession, day: datetime, detected: datetime):
    found = defaultdict(list)
    eligibility = defaultdict(list)
    params = {"day": day, "detected": detected}
    account_rows = defaultdict(list)
    previous = {}
    for account in (await db.execute(_HOLDINGS, params)).mappings():
        name = account["account"]
        if not name.startswith(("kis:", "toss:")):
            continue
        held = {
            to_db_symbol(row["symbol"])
            for row in account["holdings"]
            if isinstance(row, dict)
            and isinstance(row.get("symbol"), str)
            and scoring_inputs._holding_market(name, row) == "kr"
            and scoring_inputs._positive_quantity(row.get("quantity"))
        }
        before = previous.get(name, set())
        partial = bool(
            {"holdings_completeness_unknown", "invalid_broker_holding"}.intersection(
                account["reasons"]
            )
        )
        for symbol in held if partial else held | before:
            row = {
                "symbol": symbol,
                "active": symbol in held,
                "known_at": account["known_at"],
                "source": "holding",
                "ref": account["id"],
            }
            account_rows[name].append(row)
            found[symbol].append(row)
        previous[name] = held | before if partial else held
    watch = (await db.execute(_WATCH, params)).mappings().all()
    for row in watch:
        found[to_db_symbol(row["symbol"])].append(dict(row) | {"source": "watch"})
    for rows in (watch, *account_rows.values()):
        for symbol, intervals in membership_intervals(rows).items():
            eligibility[symbol].extend(intervals)
    for query, source, clock in (
        (_MOVERS, "mover", "known_at"),
        (_PICKS, "screener_pick", "recorded_at"),
    ):
        for row in (await db.execute(query, params)).mappings():
            symbol = to_db_symbol(row["symbol"])
            found[symbol].append(
                {"source": source, "ref": row["id"], "known_at": row[clock]}
            )
            eligibility[symbol].append((row[clock], None))
    return dict(found), dict(eligibility)


def select_price_events(events, revisions, start, end):
    prerequisites = {
        revision.event_id
        for revision in revisions
        if revision.operation == "alert_threshold"
        and start <= revision.payload["crossing_time"] < end
    }
    return [
        event
        for event in events
        if event.reason is None
        and event.event_time is not None
        and (start <= event.event_time < end or event.event_id in prerequisites)
    ]


def _line(event: Event) -> str:
    stamp = (
        event.event_time.isoformat()
        if event.event_time
        else f"{event.event_date} (시각 미확정)"
    )
    receipt = (
        event.first_received_at.isoformat() if event.first_received_at else "unknown"
    )
    outcome = event.outcome + (f"/{event.reason}" if event.reason else "")
    venue = f" ({event.venue})" if event.venue else ""
    return (
        f"{event.symbol}{venue} | {stamp} | {receipt} | {event.detected_at.isoformat()}"
        f" | {outcome} | none [event_id={event.event_id}]"
    )


def plan_ranges(
    start: datetime, end: datetime, invoked_at: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """Yield nonempty half-open KST ranges bounded by the invocation."""
    start = start.astimezone(KST)
    end = min(end, invoked_at).astimezone(KST)
    while start < end:
        midnight = datetime.combine(start.date() + timedelta(days=1), time.min, KST)
        stop = min(midnight, end)
        yield start, stop
        start = stop


def membership_cutoff(end: datetime, detected: datetime, policy: Policy) -> datetime:
    # The last included minute can close at the exclusive range boundary.
    last_day = (end - timedelta(microseconds=1)).astimezone(KST).date()
    midnight = datetime.combine(last_day + timedelta(days=1), time.min, KST)
    last_minute = (end - timedelta(microseconds=1)).replace(second=0, microsecond=0)
    last_close = last_minute + timedelta(minutes=1)
    return min(
        detected, midnight, last_close + timedelta(seconds=policy.receipt_seconds)
    )


async def record_day(
    db: AsyncSession,
    day: date,
    start: datetime,
    end: datetime,
    detected: datetime,
    policy: Policy,
    tape_root: Path | None,
) -> list[str]:
    await lock_scope(db, _SCOPE, day)
    midnight = datetime.combine(day, time.min, KST)
    prev_day = previous_trading_session("kr", day)
    previous, raw_closes = (
        await read_closes(db, prev_day, day, detected) if prev_day else ({}, {})
    )
    universe, eligibility = await _universe(
        db, midnight, membership_cutoff(end, detected, policy)
    )
    symbols = set(eligibility)
    bars = await read_bars(
        db, day=day, end=end, detected=detected, symbols=sorted(symbols)
    )
    seals = await read_seals(db, _SCOPE, midnight)
    evaluations: list[tuple[str, datetime, str]] = []
    price_seal = None
    gaps = []
    price_provenance = "sealed"
    if seals is None:
        price_provenance = "legacy_seed_unresolved"
        bars = []
    else:
        bars, pending, gaps, price_seal = apply_seals(
            seals,
            bars,
            midnight,
            end,
            detected,
            fingerprint(asdict(policy)),
            policy,
            previous,
            raw_closes,
            eligibility,
        )
        evaluations.extend((bar.symbol, bar.start, "pending") for bar in pending)
        evaluations.extend(
            (bar.symbol, bar.start, "late_visibility_provenance_gap") for bar in gaps
        )
    symbols.update(bar.symbol for bar in bars)
    # Reconstruct the prefix before publishing the requested suffix.
    events, revisions = price_events(
        bars,
        previous,
        detected,
        policy,
        scope=_SCOPE,
        eligibility=eligibility,
        comparison_closes=raw_closes,
        evaluations=evaluations,
    )
    tapes = read_book_tape(tape_root, day, sorted(symbols)) if tape_root else {}
    in_range = select_price_events(events, revisions, start, end)
    originals = {
        event.event_id: event
        for event in await price_rows(db, _SCOPE, day)
        if event.detected_at <= detected
    }
    symbols.update(event.symbol for event in originals.values())
    through = max(
        [
            end,
            *(
                event.detected_at + timedelta(minutes=policy.link_after_minutes)
                for event in ({e.event_id: e for e in in_range} | originals).values()
            ),
        ]
    )
    evidence, covered, news_corrections = await read_evidence(
        db,
        _SCOPE,
        symbols,
        through=through,
        floor=prev_day or day,
        price_day=day,
        day=max(day, detected.astimezone(KST).date()),
        detected=detected,
    )
    suppressed = [
        event
        for event in events
        if event.reason
        and event.event_time is not None
        and start <= event.event_time < end
    ]
    stored = {}
    for event in evidence:
        if event.kind != "disclosure":
            continue
        in_window = (
            start <= event.event_time < end
            if event.event_time is not None
            else event.event_date == day
        )
        if event.reason:
            if in_window:
                suppressed.append(event)
            continue
        saved = await append_disclosure(
            db,
            _SCOPE,
            event,
            allow_new=in_window and event.payload["category"] is not None,
            reconcile_day=day,
        )
        if saved is not None and in_window and saved.detected_at <= detected:
            stored[saved.event_id] = saved

    for event in in_range:
        if (original := originals.get(event.event_id)) is not None:
            stored[event.event_id] = original
            continue
        event = replace(
            event,
            payload=event.payload
            | {
                "previous_krx_close_date": prev_day,
                "universe_evidence": [
                    ref
                    for ref in universe.get(event.symbol, ())
                    if event.first_received_at
                    and ref["known_at"] <= event.first_received_at
                ],
            },
        )
        event = with_book(event, tapes.get(event.symbol), policy.book_seconds)
        stored[event.event_id] = await append_event(db, _SCOPE, event)

    prices = (
        originals
        | {key: event for key, event in stored.items() if event.kind == "price"}
    ).values()
    price_ids = {event.event_id for event in prices}
    for revision in revisions:
        if revision.event_id in price_ids and (
            revision.operation == "source_correction"
            or start <= revision.payload["crossing_time"] < end
        ):
            await append_revision(db, revision)
    blocked_evidence = set()
    for row in news_corrections:
        if row["event_id"] not in price_ids:
            continue
        blocked = await retract_evidence(
            db,
            row["event_id"],
            row["evidence_ref"],
            row["symbol"],
            f"{row['title'] or ''}\n{row['summary'] or ''}",
            row["revised_at"],
        )
        if blocked:
            blocked_evidence.add((row["event_id"], row["evidence_ref"]))

    if prev_day:
        by_symbol = defaultdict(list)
        for item in evidence:
            by_symbol[item.symbol].append(item)
        lower = datetime.combine(prev_day, time(15, 30), KST)
        for event in prices:
            for item in by_symbol[event.symbol]:
                if (event.event_id, str(item.event_id)) in blocked_evidence:
                    continue
                revision = attach_evidence(event, item, lower, policy)
                if revision:
                    await append_revision(db, revision)

    coverage = "coverage_unknown"
    coverage_day = (through.astimezone(KST) - timedelta(microseconds=1)).date()
    if prev_day and covered:
        coverage = (
            "covered"
            if any(
                item.kind == "disclosure"
                and prev_day <= item.event_date <= coverage_day
                for item in evidence
            )
            else "none_confirmed"
        )

    counts = defaultdict(Counter)
    for symbol, instant, reason in evaluations:
        if start <= instant < end:
            counts[symbol][reason] += 1
    await append_run(
        db,
        _SCOPE,
        start,
        end,
        detected,
        {
            **({"price_seal": price_seal} if price_seal is not None else {}),
            "price_provenance": price_provenance,
            "late_visibility_gaps": [
                {
                    "symbol": bar.symbol,
                    "venue": bar.normalized_venue,
                    "session": bar.session,
                    "bar_start": bar.start,
                    "first_received_at": bar.received_at,
                    "source_id": bar.source_id,
                }
                for bar in gaps
                if start <= bar.start < end
            ],
            "policy": asdict(policy),
            "universe": universe,
            "bars_by_symbol": {
                symbol: sum(counter.values()) for symbol, counter in counts.items()
            },
            "no_bars": dict.fromkeys(
                sorted(symbols - counts.keys()), "coverage_unknown"
            ),
            "evaluation_outcomes": dict(counts),
            "suppressed": [asdict(event) for event in suppressed],
            "disclosure_coverage": {
                "source": "dart",
                "through": through,
                "status": coverage,
            },
        },
    )
    return [
        _line(event)
        for event in sorted(
            [*stored.values(), *suppressed],
            key=lambda event: (
                event.event_date,
                event.event_time is None,
                event.event_time,
                event.symbol,
            ),
        )
    ]

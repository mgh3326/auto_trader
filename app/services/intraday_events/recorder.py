"""Manual record-only orchestration over existing stored evidence."""

from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.services.candidate_scoring import inputs as scoring_inputs
from app.services.candidate_scoring.runs import read_run
from app.services.intraday_events.detect import (
    KST,
    Event,
    Policy,
    attach_evidence,
    price_events,
)
from app.services.intraday_events.inputs import (
    dart_coverage,
    read_bars,
    read_closes,
    read_evidence,
    with_book,
)
from app.services.intraday_events.store import (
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
    SELECT id, account, holdings, greatest(observed_at, created_at) AS known_at
    FROM review.account_value_snapshots
    WHERE market = 'account' AND greatest(observed_at, created_at) BETWEEN :day AND :detected
    UNION ALL
    SELECT * FROM (
        SELECT DISTINCT ON (account) id, account, holdings, greatest(observed_at, created_at)
        FROM review.account_value_snapshots
        WHERE market = 'account' AND greatest(observed_at, created_at) < :day
        ORDER BY account, greatest(observed_at, created_at) DESC, id DESC
    ) AS seed
    ORDER BY known_at, id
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
        for symbol in held | previous.get(name, set()):
            row = {
                "symbol": symbol,
                "active": symbol in held,
                "known_at": account["known_at"],
                "source": "holding",
                "ref": account["id"],
            }
            account_rows[name].append(row)
            found[symbol].append(row)
        previous[name] = held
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


def _line(event: Event, run: dict | None) -> str:
    stamp = (
        event.event_time.isoformat()
        if event.event_time
        else f"{event.event_date} (시각 미확정)"
    )
    receipt = (
        event.first_received_at.isoformat() if event.first_received_at else "unknown"
    )
    outcome = event.outcome + (f"/{event.reason}" if event.reason else "")
    ref = (
        f"/trading/api/candidate-scoring/runs/{run['run_id']}"
        if run
        else "candidate_run=unavailable"
    )
    return f"{event.symbol} | {stamp} | {receipt} | {event.detected_at.isoformat()} | {outcome} | read-only ({ref})"


def membership_cutoff(end: datetime, detected: datetime, policy: Policy) -> datetime:
    # The last included minute can close at the exclusive range boundary.
    last_day = (end - timedelta(microseconds=1)).astimezone(KST).date()
    midnight = datetime.combine(last_day + timedelta(days=1), time.min, KST)
    return min(detected, midnight, end + timedelta(seconds=policy.receipt_seconds))


async def record_day(
    db: AsyncSession,
    day: date,
    start: datetime,
    end: datetime,
    detected: datetime,
    policy: Policy,
    tape_root: Path | None,
) -> list[str]:
    await lock_scope(db, _SCOPE, day.isoformat())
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
    # Keep pre-range bars for venue opening bases and existing moves.
    evaluations: list[tuple[str, datetime, str]] = []
    events, revisions = price_events(
        bars,
        previous,
        detected,
        policy,
        eligibility=eligibility,
        comparison_closes=raw_closes,
        evaluations=evaluations,
    )
    tapes = read_book_tape(tape_root, day, sorted(symbols)) if tape_root else {}
    evidence = await read_evidence(
        db,
        _SCOPE,
        symbols,
        floor=prev_day or day,
        price_day=day,
        day=max(day, detected.astimezone(KST).date()),
        detected=detected,
    )
    in_range = select_price_events(events, revisions, start, end)
    suppressed = [
        event
        for event in events
        if event.reason
        and event.event_time is not None
        and start <= event.event_time < end
    ]
    for event in evidence:
        if (
            (
                (event.event_time is not None and start <= event.event_time < end)
                or (event.event_time is None and event.event_date == day)
            )
            and event.reason is None
            and (event.kind == "news" or event.payload["category"] is not None)
        ):
            in_range.append(event)

    stored = {}
    for event in in_range:
        if event.kind == "price":
            event = replace(
                event,
                payload=event.payload
                | {
                    "previous_krx_close_date": prev_day,
                    "universe_evidence": [
                        ref
                        for ref in universe[event.symbol]
                        if event.first_received_at
                        and ref["known_at"] <= event.first_received_at
                    ],
                },
            )
            event = with_book(event, tapes.get(event.symbol), policy.book_seconds)
        stored[event.event_id] = await append_event(db, _SCOPE, event)

    prices = await price_rows(
        db, _SCOPE, day, symbols | {item.symbol for item in evidence}
    )
    price_ids = {event.event_id for event in prices}
    for revision in revisions:
        if revision.event_id in price_ids and (
            revision.operation == "source_correction"
            or start <= revision.payload["crossing_time"] < end
        ):
            await append_revision(db, revision)
    if prev_day:
        by_symbol = defaultdict(list)
        for item in evidence:
            by_symbol[item.symbol].append(item)
        lower = datetime.combine(prev_day, time(15, 30), KST)
        for event in prices:
            for item in by_symbol[event.symbol]:
                if item.reason == "news_relation_retracted":
                    await retract_evidence(db, event.event_id, item)
                    continue
                revision = attach_evidence(event, item, lower, policy)
                if revision:
                    await append_revision(db, revision)

    coverage = "coverage_unknown"
    if prev_day and await dart_coverage(db, prev_day, day, detected):
        coverage = (
            "covered"
            if any(
                item.kind == "disclosure" and prev_day <= item.event_date <= day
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
            "disclosure_coverage": coverage,
        },
    )
    candidate_run = await read_run(db, "kr") if stored or suppressed else None
    return [
        _line(event, candidate_run)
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

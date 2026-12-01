"""Manual record-only orchestration over existing stored evidence."""

from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import date, datetime, time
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
    SELECT DISTINCT ON (symbol) symbol, version, recorded_at, removed
    FROM public.operator_watchlist_history
    WHERE market = 'kr' AND recorded_at <= :detected
    ORDER BY symbol, version DESC
""")


async def _universe(
    db: AsyncSession, day: datetime, detected: datetime
) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = defaultdict(list)
    params = {"day": day, "detected": detected, "cutoff": detected}
    accounts = (await db.execute(scoring_inputs._HOLDINGS, params)).mappings()
    for account in accounts:
        if not account["account"].startswith(("kis:", "toss:")):
            continue
        for row in account["holdings"]:
            if (
                isinstance(row, dict)
                and isinstance(row.get("symbol"), str)
                and scoring_inputs._holding_market(account["account"], row) == "kr"
                and scoring_inputs._positive_quantity(row.get("quantity"))
            ):
                found[to_db_symbol(row["symbol"])].append(
                    {
                        "source": "holding",
                        "known_at": account["observed_at"],
                    }
                )
    for row in (await db.execute(_WATCH, params)).mappings():
        if not row["removed"]:
            found[to_db_symbol(row["symbol"])].append(
                {
                    "source": "watch",
                    "ref": row["version"],
                    "known_at": row["recorded_at"],
                }
            )
    for query, source, clock in (
        (_MOVERS, "mover", "known_at"),
        (_PICKS, "screener_pick", "recorded_at"),
    ):
        for row in (await db.execute(query, params)).mappings():
            found[to_db_symbol(row["symbol"])].append(
                {
                    "source": source,
                    "ref": row["id"],
                    "known_at": row[clock],
                }
            )
    return dict(found)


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
    previous = await read_closes(db, prev_day, detected) if prev_day else {}
    universe = await _universe(db, midnight, min(end, detected))
    symbols = set(universe)
    bars = await read_bars(
        db, day=day, end=end, detected=detected, symbols=sorted(symbols)
    )
    # Keep pre-range bars for venue opening bases and existing moves.
    events, revisions = price_events(
        bars,
        previous,
        detected,
        policy,
        eligible_at={
            symbol: min(ref["known_at"] for ref in refs)
            for symbol, refs in universe.items()
        },
    )
    tapes = read_book_tape(tape_root, day, sorted(symbols)) if tape_root else {}
    evidence = await read_evidence(
        db,
        _SCOPE,
        symbols,
        floor=prev_day or day,
        day=max(day, detected.astimezone(KST).date()),
        detected=detected,
    )
    in_range = [
        event
        for event in events
        if event.event_time is not None and start <= event.event_time < end
    ]
    for event in evidence:
        if (
            (event.event_time is not None and start <= event.event_time < end)
            or (event.event_time is None and event.event_date == day)
        ) and (event.kind == "news" or event.payload["category"] is not None):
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

    prices = await price_rows(db, _SCOPE, day, symbols)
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

    await append_run(
        db,
        _SCOPE,
        start,
        end,
        detected,
        {
            "policy": asdict(policy),
            "universe": universe,
            "bars_by_symbol": Counter(bar.symbol for bar in bars),
            "no_bars": dict.fromkeys(
                sorted(symbols - {b.symbol for b in bars}), "coverage_unknown"
            ),
            "evaluation_outcomes": Counter(
                event.reason or "recorded" for event in stored.values()
            ),
            "disclosure_coverage": coverage,
        },
    )
    candidate_run = await read_run(db, "kr") if stored else None
    return [
        _line(event, candidate_run)
        for event in sorted(
            stored.values(),
            key=lambda event: (
                event.event_date,
                event.event_time is None,
                event.event_time,
                event.symbol,
            ),
        )
    ]

"""The plan-outcome report with one closed outcome per scoring candidate (hk 8468).

One read-only snapshot answers both halves: the level-plan cohort (hk 7963) and,
for the scoring runs behind it, every buy and sell candidate. Each order source is
read under its own savepoint; a source that cannot be read is reported and no
candidate is called unfilled, refused or untouched on the strength of its absence.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_outcomes import horizons, paths, readers, records, rules
from app.services.candidate_outcomes.models import CandidateOutcome, CandidateReport
from app.services.level_plans.outcomes import (
    DEFAULT_PAGE_SIZE,
    Cohort,
    OutcomeMarket,
    cohort_report,
    evaluate_plan_ids,
    read_cohort,
    stream_plan_bars,
)
from app.services.level_plans.scoring import SCORING_MARKET
from app.services.retro_v1.envelope import read_snapshot

MAX_CANDIDATES = 2000
MAX_RUNS = 300
BOARDS = ("buy", "sell")


async def _guarded[T](
    db: AsyncSession,
    sources: dict[str, str],
    name: str,
    read: Callable[[], Awaitable[T]],
    default: T,
) -> T:
    try:
        async with db.begin_nested():
            result = await read()
    except SQLAlchemyError:
        sources[name] = "unavailable"
        return default
    sources.setdefault(name, "ok")
    return result


def _used_observation(row: Mapping[str, Any]) -> tuple[datetime | None, ...]:
    """Event and receipt time of the latest observation the row actually used."""
    latest: tuple[datetime, datetime | None] | None = None
    for factor in (row.get("factors") or {}).values():
        observation = factor.get("observation")
        if not observation or factor.get("usage") not in (None, "used"):
            continue
        event = records.parse_instant(observation.get("event_at"))
        if event is None:
            continue
        if latest is None or event > latest[0]:
            latest = (
                event,
                records.parse_instant(observation.get("first_observed_at")),
            )
    return (None, None) if latest is None else latest


def candidates_of(run: Mapping[str, Any], market: OutcomeMarket) -> list:
    """The buy and sell scoring rows of one stored run."""
    zone = ZoneInfo(
        {"us": "America/New_York", "upbit": "UTC"}.get(market, "Asia/Seoul")
    )
    cutoff = run["cutoff_at"]
    found = []
    for board in BOARDS:
        for row in run["payload"].get(board) or []:
            event, received = _used_observation(row)
            found.append(
                rules.Candidate(
                    scoring_run_id=UUID(str(run["id"])),
                    board=board,
                    symbol=row["symbol"],
                    row_kind=row.get("row_kind"),
                    rank=row.get("rank"),
                    market=market,
                    session_date=cutoff.astimezone(zone).date(),
                    run_session=run["session"],
                    run_cutoff_at=cutoff,
                    market_event_at=event,
                    first_received_at=received,
                )
            )
    return found


def _plan_fact(row: Mapping[str, Any], siblings: Mapping) -> rules.PlanFact:
    key = (row["symbol"], row["plan_version"])
    return rules.PlanFact(
        plan_id=row["plan_id"],
        batch_id=row["batch_id"],
        plan_version=row["plan_version"],
        symbol=row["symbol"],
        state=row["state"],
        side=row["side"] or "buy",
        account_type=row["account_type"],
        account=row["account"],
        reason_code=row["reason_code"],
        mock_only=bool(row["mock_only"]),
        valid_until=row["valid_until"],
        buy_limit_price=row["buy_limit_price"],
        sell_target_price=row["sell_target_price"],
        stop_price=row["stop_price"],
        quantity=row["quantity"],
        rule_version=row["rule_version"],
        rationale_codes=tuple(row["rationale_codes"] or ()),
        scoring_row_kind=row["scoring_row_kind"],
        batch_observed_at=row["batch_observed_at"],
        batch_cutoff_at=row["batch_cutoff_at"],
        sibling_ids=frozenset(siblings.get(key, ())) | {row["plan_id"]},
    )


async def _order_records(
    db: AsyncSession,
    market: OutcomeMarket,
    plan_ids: Collection[int],
    now: datetime,
    sources: dict[str, str],
) -> list[records.OrderRecord]:
    """Every order record any journal binds to one of the plan ids."""
    if not plan_ids:
        return []
    mock = await _guarded(
        db,
        sources,
        "mock_strategy_orders",
        lambda: readers.read_mock_legs(db, plan_ids),
        [],
    )
    children = await _guarded(
        db,
        sources,
        "execution_intents",
        lambda: readers.read_intent_children(db, plan_ids, now),
        [],
    )
    found: list[records.OrderRecord] = []
    found.extend(await _intent_records(db, children, now, sources))
    keys = {}
    for row in mock:
        if row["venue"] != "kis_mock":
            continue
        key = records.order_key(
            broker="kis",
            account_mode="mock",
            symbol=row["symbol"],
            side=row["side"],
            currency="KRW",
            order_no=row["broker_order_id"],
            sent_at=records.parse_instant(row["opened_at"])
            or records.parse_instant((row["meta"] or {}).get("recorded_at")),
        )
        if key is not None:
            keys[row["id"]] = key
    fills = await _guarded(
        db,
        sources,
        "execution_ledger",
        lambda: readers.read_ledger_fills(db, set(keys.values()), now),
        {},
    )
    for row in mock:
        execs = records.execution_evidence(fills.get(keys.get(row["id"]), ()))
        record = records.mock_record(row, execs)
        if record is not None:
            found.append(record)
    if market == "upbit":
        pilot = await _guarded(
            db,
            sources,
            "upbit_pilot_events",
            lambda: readers.read_upbit_pilot(db, plan_ids, now),
            [],
        )
        found.extend(records.upbit_pilot_records(pilot))
    if market == "kr_nxt":
        pilot = await _guarded(
            db,
            sources,
            "kis_nxt_pilot_events",
            lambda: readers.read_nxt_pilot(db, plan_ids, now),
            [],
        )
        found.extend(records.nxt_pilot_records(pilot))
    return [record for record in found if record.at is None or record.at <= now]


async def _intent_records(
    db: AsyncSession, children: list, now: datetime, sources: dict[str, str]
) -> list[records.OrderRecord]:
    submitted = [row for row in children if row["child_id"] is not None]
    correlations = {
        f"{records.E1_CORRELATION_PREFIX}{row['idempotency_key']}"
        for row in submitted
        if row["account"] == "kis_mock"
    }
    live_numbers = {
        records.normalize_order_id(row["broker_order_id"])
        for row in submitted
        if row["account"] == "kis_live" and row["broker_order_id"]
    }
    toss_ids = {
        row["broker_order_id"]
        for row in submitted
        if row["account"] == "toss_live" and row["broker_order_id"]
    }
    mock_rows, live_rows, toss_rows = [], [], []
    if correlations:
        mock_rows = await _guarded(
            db,
            sources,
            "kis_mock_order_ledger",
            lambda: readers.read_kis_mock_ledger(db, correlations),
            [],
        )
    if live_numbers:
        live_rows = await _guarded(
            db,
            sources,
            "kis_live_order_ledger",
            lambda: readers.read_kis_live_ledger(db, live_numbers),
            [],
        )
    if toss_ids:
        toss_rows = await _guarded(
            db,
            sources,
            "toss_live_order_ledger",
            lambda: readers.read_toss_ledger(db, toss_ids),
            [],
        )
    ledgers, keys = {}, {}
    for row in submitted:
        ledger, key = _ledger_of(row, mock_rows, live_rows, toss_rows)
        ledgers[row["child_id"]] = ledger
        if key is not None:
            keys[row["child_id"]] = key
    fills = await _guarded(
        db,
        sources,
        "execution_ledger",
        lambda: readers.read_ledger_fills(db, set(keys.values()), now),
        {},
    )
    found = []
    for row in children:
        execs = records.execution_evidence(fills.get(keys.get(row["child_id"]), ()))
        record = records.e1_record(row, ledgers.get(row["child_id"]), execs)
        if record is not None:
            found.append(record)
    return found


def _ledger_of(
    child: Mapping[str, Any], mock_rows: list, live_rows: list, toss_rows: list
) -> tuple[Mapping[str, Any] | None, records.OrderKey | None]:
    """The one broker-ledger row and fill identity of a submit child."""
    account = child["account"]
    sent_at = child["requested_at"]
    number = child["broker_order_id"]
    if account == "kis_mock":
        correlation = f"{records.E1_CORRELATION_PREFIX}{child['idempotency_key']}"
        matched = [r for r in mock_rows if r["correlation_id"] == correlation]
        ledger = matched[0] if len(matched) == 1 else None
        number = number or (None if ledger is None else ledger["order_no"])
        identity = ("kis", "mock", "KRW")
    elif account == "kis_live":
        day = sent_at.astimezone(ZoneInfo("Asia/Seoul")).date()
        matched = [
            r
            for r in live_rows
            if r["order_number"] == records.normalize_order_id(number)
            and r["order_day"] == day
            and r["symbol"] == child["symbol"]
            and r["side"] == child["side"]
        ]
        ledger = matched[0] if len(matched) == 1 else None
        identity = ("kis", "live", "KRW")
    else:
        matched = [r for r in toss_rows if r["broker_order_id"] == number]
        ledger = matched[0] if len(matched) == 1 else None
        identity = ("toss", "live", "USD")
    broker, mode, currency = identity
    key = records.order_key(
        broker=broker,
        account_mode=mode,
        symbol=child["symbol"],
        side=child["side"],
        currency=currency,
        order_no=number,
        sent_at=sent_at,
    )
    return ledger, key


async def _touches(
    db: AsyncSession,
    market: OutcomeMarket,
    cohort: Cohort,
    plans: Collection[rules.PlanFact],
    now: datetime,
) -> dict[int, rules.Touch]:
    known = {row.plan_id: row for row in cohort.rows}
    found = {
        plan.plan_id: rules.touch_from_row(known[plan.plan_id])
        for plan in plans
        if plan.plan_id in known
    }
    missing = [p for p in plans if p.plan_id not in known]
    buys = [p.plan_id for p in missing if p.side != "reduce"]
    if buys:
        rows, _ = await evaluate_plan_ids(db, market, buys, now)
        found.update({row.plan_id: rules.touch_from_row(row) for row in rows})
    reduces = {p.plan_id: p for p in missing if p.side == "reduce"}
    if reduces:
        async for stored in stream_plan_bars(db, market, list(reduces), now):
            plan = reduces[stored.first.id]
            found[plan.plan_id] = rules.sell_touch(
                plan,
                stored.bars,
                cutoff_at=stored.first.cutoff_at,
                evaluated_at=now,
                covered_until=stored.covered_until,
                unreconciled_close=stored.first.unreconciled_close,
            )
    return found


async def _fill_horizons(
    db: AsyncSession,
    candidate: rules.Candidate,
    plan: rules.PlanFact,
    fill: rules.FillFacts,
    now: datetime,
    sources: dict[str, str],
) -> list:
    data = horizons.FillBars()
    since = fill.measured_from
    if since is not None:
        session = horizons.session_of(candidate.market, since)
        if isinstance(session, horizons.Session):
            data = await _guarded(
                db,
                sources,
                "minute_bars",
                lambda: readers.read_fill_bars(
                    db,
                    candidate.market,
                    candidate.symbol,
                    start=horizons.ceil_minute(since),
                    end=session.end + timedelta(minutes=1),
                    cutoff_at=plan.batch_cutoff_at,
                    evaluated_at=now,
                ),
                horizons.FillBars(unavailable="bars_unavailable"),
            )
    return horizons.compute(
        candidate.market, candidate.side, fill.block.price, since, data, now
    )


_ORDER_SOURCES = frozenset(
    {
        "mock_strategy_orders",
        "execution_intents",
        "kis_mock_order_ledger",
        "kis_live_order_ledger",
        "toss_live_order_ledger",
        "execution_ledger",
        "upbit_pilot_events",
        "kis_nxt_pilot_events",
    }
)


async def candidate_section(
    db: AsyncSession,
    market: OutcomeMarket,
    cohort: Cohort,
    now: datetime,
    *,
    start_date: date | None,
    end_date: date | None,
    run_id: str | None,
    batch_id: int | None,
    limit: int | None,
    offset: int,
) -> dict[str, Any]:
    """The candidate half of the report. The caller owns the snapshot."""
    sources: dict[str, str] = {}

    def unavailable(reason: str) -> dict[str, Any]:
        return {
            "candidates": None,
            "candidate_unavailable_reason": reason,
            "candidate_sources": sources,
        }

    # With a date filter the dates select the candidates, so a later page that
    # also sends the report's ``batch_id`` reads the same runs.
    dated = run_id is None and (start_date is not None or end_date is not None)

    async def load_runs():
        run_ids = await readers.read_batch_run_ids(
            db,
            market,
            now,
            start_date=start_date,
            end_date=end_date,
            run_id=run_id,
            batch_id=None if dated else batch_id,
        )
        run_ids |= {
            str(row.scoring_run_id) for row in cohort.rows if row.scoring_run_id
        }
        if run_id is not None:
            run_ids.add(run_id)
        if not run_ids and not dated:
            return []
        return await readers.read_runs(
            db,
            market,
            SCORING_MARKET[market],
            now,
            run_ids=run_ids,
            start_date=start_date,
            end_date=end_date,
            dated=dated,
            probe=MAX_RUNS + 1,
        )

    runs = await _guarded(db, sources, "scoring_runs", load_runs, None)
    if runs is None:
        return unavailable("scoring_runs_unavailable")
    candidates = [c for run in runs for c in candidates_of(run, market)]
    if len(runs) > MAX_RUNS or len(candidates) > MAX_CANDIDATES:
        return unavailable("cohort_too_large")
    ids = sorted({str(c.scoring_run_id) for c in candidates})
    plan_rows, planned_runs, sibling_rows = [], set(), []
    if ids:
        plan_rows = await readers.read_plans(db, market, ids, now)
        planned_runs = await readers.read_planned_runs(db, market, ids, now)
    plan_ids = [row["plan_id"] for row in plan_rows]
    if plan_ids:
        sibling_rows = await readers.read_siblings(db, market, plan_ids, now)
    siblings: dict[tuple, set[int]] = {}
    for row in sibling_rows:
        siblings.setdefault((row["symbol"], row["plan_version"]), set()).add(row["id"])
    plans: dict[tuple[str, str], list[rules.PlanFact]] = {}
    for row in plan_rows:
        key = (row["scoring_run_id"], row["symbol"])
        plans.setdefault(key, []).append(_plan_fact(row, siblings))
    every_id = sorted({i for found in siblings.values() for i in found} | set(plan_ids))
    orders = await _order_records(db, market, every_id, now, sources)
    sources_ok = not any(
        state == "unavailable"
        for name, state in sources.items()
        if name in _ORDER_SOURCES
    )
    prepared = []
    need_touch: dict[int, rules.PlanFact] = {}
    for candidate in candidates:
        for_symbol = plans.get((str(candidate.scoring_run_id), candidate.symbol), [])
        matched = rules.match_plans(candidate, for_symbol)
        prepared.append((candidate, matched, bool(for_symbol)))
        primary = rules.primary_plan(matched)
        if primary is not None and primary.state == "active":
            pairs = rules.candidate_records(candidate, matched, orders)
            if not any(record.sent or record.refused for record, _ in pairs):
                need_touch[primary.plan_id] = primary
    touches = await _touches(db, market, cohort, list(need_touch.values()), now)
    live = None
    if market in ("kr", "us"):
        live = await _guarded(
            db,
            sources,
            "strategy_registry",
            lambda: readers.read_live_strategies(db, market),
            None,
        )
    gates = paths.gate_snapshot()
    found: list[CandidateOutcome] = []
    for candidate, matched, symbol_planned in prepared:
        verdict = rules.classify(
            candidate,
            matched,
            orders,
            touches,
            batch_exists=str(candidate.scoring_run_id) in planned_runs,
            symbol_planned=symbol_planned,
            sources_ok=sources_ok,
            evaluated_at=now,
        )
        fill = rules.fill_facts(candidate, verdict)
        measured = []
        if fill is not None:
            measured = await _fill_horizons(
                db, candidate, verdict.plan, fill, now, sources
            )
        touched = None if verdict.touch is None else verdict.touch.touched_at
        found.append(
            CandidateOutcome(
                scoring_run_id=candidate.scoring_run_id,
                board=candidate.board,
                symbol=candidate.symbol,
                row_kind=candidate.row_kind,
                rank=candidate.rank,
                market=market,
                session_date=candidate.session_date,
                run_session=candidate.run_session,
                run_cutoff_at=candidate.run_cutoff_at,
                outcome=verdict.outcome,
                final=verdict.final,
                reason=verdict.reason,
                evidence=verdict.evidence,
                order_rows=list(verdict.order_rows),
                plan=None if verdict.plan is None else verdict.plan.ref(),
                touched_at=touched,
                touch_label=None if touched is None else "touch, not a fill",
                fill=None if fill is None else fill.block,
                horizons=measured,
                timestamps=rules.timestamps(candidate, verdict, fill),
                not_run=paths.not_run(
                    candidate,
                    verdict,
                    evaluated_at=now,
                    gates=gates,
                    live_strategies=live,
                ),
            )
        )
    counts: dict[str, int] = {}
    for item in found:
        key = item.outcome or "undetermined"
        counts[key] = counts.get(key, 0) + 1
    end = len(found) if limit is None else offset + limit
    return {
        "candidates": found[offset:end],
        "candidate_total": len(found),
        "candidate_next_offset": end if end < len(found) else None,
        "candidate_counts": counts,
        "candidate_sources": sources,
    }


async def read_candidate_report(
    db: AsyncSession,
    market: OutcomeMarket,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    run_id: UUID | None = None,
    batch_id: int | None = None,
    evaluated_at: datetime | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    candidate_offset: int = 0,
    all_candidates: bool = False,
) -> CandidateReport:
    """Plan rows and candidate outcomes from one read-only snapshot.

    ``limit`` pages both lists; ``offset`` is the plan-row page and
    ``candidate_offset`` the candidate page. ``all_candidates`` returns every
    candidate (the CLI).
    """
    now = evaluated_at if evaluated_at is not None else datetime.now(UTC)
    run = None if run_id is None else str(run_id)
    async with read_snapshot(db):
        cohort = await read_cohort(
            db,
            market,
            now,
            start_date=start_date,
            end_date=end_date,
            run_id=run,
            batch_id=batch_id,
        )
        section = await candidate_section(
            db,
            market,
            cohort,
            now,
            start_date=start_date,
            end_date=end_date,
            run_id=run,
            batch_id=batch_id,
            limit=None if all_candidates else limit,
            offset=candidate_offset,
        )
    base = cohort_report(cohort, now, limit=limit, offset=offset)
    return CandidateReport(**dict(base), **section)

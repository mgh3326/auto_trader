"""Assemble the KR symbol funnel rows from stored data (hk 8013).

One function, ``trace``, is the single source of the rows: the CLI and the MCP
tool both call it, so they cannot disagree. It opens one ``REPEATABLE READ READ
ONLY`` snapshot, runs SELECTs only, then judges every (symbol, session) with
the pure rules in ``rules``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_symbol_funnel import reader, rules
from app.services.kr_symbol_funnel.vocabulary import (
    SESSION_BY_NAME,
    SESSIONS,
    STAGES,
    SessionSpec,
)

KST = ZoneInfo("Asia/Seoul")
SYMBOL = re.compile(r"^[0-9A-Z]{6}$")
MAX_SYMBOLS = 30
#: Scoring runs and plans older than this before the day are not "in force".
LOOKBACK = timedelta(days=4)
#: How long after a session ends a minute may still arrive and count (the
#: collector runs every 5 minutes and a run can take several).
RECEIPT_GRACE = timedelta(minutes=30)

ROW_KEYS = (
    "symbol",
    "date",
    "session",
    "stage",
    "state",
    "reason",
    "known_at",
    "missing_source",
    "detail",
)


class FunnelInputError(ValueError):
    """The caller's symbols, date or sessions are not acceptable."""


def at_kst(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=KST).astimezone(UTC)


def normalize_symbols(raw: Sequence[str]) -> tuple[str, ...]:
    symbols = tuple(
        dict.fromkeys(str(s).strip().upper() for s in raw if str(s).strip())
    )
    if not symbols:
        raise FunnelInputError("at least one KR symbol is required")
    if len(symbols) > MAX_SYMBOLS:
        raise FunnelInputError(f"at most {MAX_SYMBOLS} symbols per call")
    bad = [s for s in symbols if not SYMBOL.fullmatch(s)]
    if bad:
        raise FunnelInputError(f"not KR symbols (6 digits or capitals): {bad}")
    return symbols


def select_sessions(names: Sequence[str] | None) -> tuple[SessionSpec, ...]:
    if not names:
        return SESSIONS
    unknown = [n for n in names if n not in SESSION_BY_NAME]
    if unknown:
        raise FunnelInputError(
            f"unknown sessions {unknown}; use {sorted(SESSION_BY_NAME)}"
        )
    wanted = set(names)
    return tuple(s for s in SESSIONS if s.name in wanted)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(KST).isoformat()


def wire_row(
    symbol: str, day: date, session: str, row: rules.StageRow
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "date": day.isoformat(),
        "session": session,
        "stage": row.stage,
        "state": row.state,
        "reason": row.reason,
        "known_at": _iso(row.known_at),
        "missing_source": row.missing_source,
        "detail": row.detail,
    }


def classify_order(
    source: str, state: str | None, filled_qty: Any, quantity: Any
) -> str | None:
    """Closed order word of one stored record; ``None`` = not a sent order."""
    raw = (state or "").lower()
    if raw in {"planned", "previewed", "validated", "stale"}:
        return None
    filled = float(filled_qty) if filled_qty is not None else 0.0
    ordered = float(quantity) if quantity is not None else None
    if filled > 0:
        return "filled" if ordered is not None and filled >= ordered else "partial"
    if raw in {"fill", "filled"}:
        return "filled"
    if raw in {"submitted", "accepted", "pending", "sending", "resting", "partial"}:
        return "open"
    if raw in {"refused", "not_sent"}:
        return "refused"
    if raw in {"rejected", "failed", "cancel_rejected"}:
        return "rejected"
    if raw in {"cancelled", "canceled", "expired", "replaced"}:
        return "cancelled"
    return "unknown"


async def trace(
    db: AsyncSession,
    symbols: Sequence[str],
    day: date,
    *,
    sessions: Sequence[str] | None = None,
    now: datetime | None = None,
    fixed_list: Sequence[str] = (),
    first_quotes: Mapping[tuple[str, str], tuple[datetime | None, str]] | None = None,
) -> list[dict[str, Any]]:
    """The funnel rows of ``symbols`` on ``day`` (KST), one stage row each.

    ``first_quotes`` maps ``(symbol, session)`` to the first recorded quote time
    and its source; without it the quote part of ``first_minute`` is ``not_read``.
    """
    from app.services.level_plans.outcomes import evaluate_plan_ids
    from app.services.retro_v1.envelope import read_snapshot

    symbols = normalize_symbols(symbols)
    specs = select_sessions(sessions)
    now = now if now is not None else datetime.now(UTC)
    day_start = at_kst(day, time(0, 0))
    day_end = day_start + timedelta(days=1)
    since = day_start - LOOKBACK
    sym = {"symbols": symbols}
    async with read_snapshot(db):
        universe = {
            r["symbol"]: r["nxt_eligible"]
            for r in await reader.run(db, "universe", **sym)
        }
        minutes = await reader.run(
            db, "minutes", **sym, start_at=day_start, end_at=day_end
        )
        collector = await reader.run(
            db, "collector", start_at=day_start, end_at=day_end
        )
        pick_log = {
            r["symbol"]
            for r in await reader.run(
                db, "pick_log", **sym, start_at=day_start, end_at=day_end
            )
        }
        captured = {
            r["symbol"] for r in await reader.run(db, "first_capture", **sym, day=day)
        }
        holdings = [r["body"] for r in await reader.run(db, "holdings", end_at=day_end)]
        runs = await reader.run(db, "runs", end_at=day_end, since=since)
        run_rows = await reader.run(db, "run_rows", **sym, end_at=day_end, since=since)
        plans = await reader.run(db, "plans", **sym, end_at=day_end, since=since)
        batches = await reader.run(db, "plan_batches", end_at=day_end, since=since)
        orders = await reader.run(
            db, "orders", **sym, start_at=day_start, end_at=day_end
        )
        outcomes: dict[tuple[str, int], rules.OutcomeFact] = {}
        for spec in specs:
            end = at_kst(day, spec.end)
            at = min(now, end + RECEIPT_GRACE)
            ids = [
                p["id"]
                for p in plans
                if p["market"] == spec.plan_market
                and p["state"] == "active"
                and p["observed_at"] < end
                and p["valid_until"] is not None
                and p["valid_until"] > at_kst(day, spec.start)
            ]
            if not ids:
                continue
            evaluated, _ = await evaluate_plan_ids(db, spec.plan_market, ids, at)
            for row in evaluated:
                result = row
                if (
                    row.outcome == "target_before_touch"
                    and row.if_not_cancelled is not None
                ):
                    # The funnel describes what the existing order path could reach.
                    result = row.if_not_cancelled
                outcomes[(spec.name, row.plan_id)] = rules.OutcomeFact(
                    result.outcome, result.reason, result.touched_at
                )

    minute_by = {(m["symbol"], m["venue"], m["segment"]): m for m in minutes}
    collector_by = {(c["venue"], c["segment"]): c["symbols"] for c in collector}
    run_meta = {r["run_id"]: r for r in runs}
    rows_by_symbol: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for item in run_rows:
        rows_by_symbol[item["symbol"]][item["run_id"]] = reader.parse_run_row(
            item["body"]
        )
    plans_by = defaultdict(list)
    for p in plans:
        plans_by[(p["symbol"], p["market"])].append(p)
    order_by = defaultdict(list)
    for o in orders:
        if o["side"] != "buy":
            continue
        word = classify_order(o["source"], o["state"], o["filled_qty"], o["quantity"])
        if word is not None:
            order_by[o["symbol"]].append(
                rules.OrderFact(o["source"], o["ref"], word, o["at"])
            )

    result: list[dict[str, Any]] = []
    for symbol in symbols:
        for spec in specs:
            start, end = at_kst(day, spec.start), at_kst(day, spec.end)
            stage_rows = _stage_rows(
                symbol=symbol,
                spec=spec,
                start=start,
                end=end,
                day_start=day_start,
                universe=universe,
                minute=minute_by.get((symbol, spec.venue, spec.segment)),
                collector_symbols=collector_by.get((spec.venue, spec.segment), 0),
                origins=rules.OriginFacts(
                    pick_log=symbol in pick_log,
                    first_capture=symbol in captured,
                    holdings=reader.holdings_contain(holdings, symbol),
                    fixed_list=symbol in fixed_list,
                ),
                runs=[
                    rules.ScoringFact(
                        run_id=meta["run_id"],
                        cutoff_at=meta["cutoff_at"],
                        stored_at=meta["stored_at"],
                        policy=meta["policy"],
                        on_board=meta["run_id"] in rows_by_symbol[symbol],
                        **_scoring_kwargs(rows_by_symbol[symbol].get(meta["run_id"])),
                    )
                    for meta in run_meta.values()
                    if meta["stored_at"] < end
                ],
                plan_rows=plans_by.get((symbol, spec.plan_market), []),
                batches=[
                    b
                    for b in batches
                    if b["market"] == spec.plan_market and b["observed_at"] < end
                ],
                outcomes=outcomes,
                orders=order_by.get(symbol, []),
                first_quote=(first_quotes or {}).get((symbol, spec.name)),
            )
            for row in stage_rows:
                result.append(wire_row(symbol, day, spec.name, row))
    return result


def _scoring_kwargs(parsed: dict[str, Any] | None) -> dict[str, Any]:
    if parsed is None:
        return {}
    return {
        "rank": parsed["rank"],
        "readiness": parsed["readiness"],
        "pending_news": parsed["pending_news"],
        "unavailable": parsed["unavailable"],
        "exclusion": parsed["exclusion"],
        "not_used": parsed["not_used"],
    }


def _stage_rows(
    *,
    symbol: str,
    spec: SessionSpec,
    start: datetime,
    end: datetime,
    day_start: datetime,
    universe: Mapping[str, bool | None],
    minute: Mapping[str, Any] | None,
    collector_symbols: int,
    origins: rules.OriginFacts,
    runs: list[rules.ScoringFact],
    plan_rows: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    outcomes: Mapping[Any, rules.OutcomeFact],
    orders: list[rules.OrderFact],
    first_quote: tuple[datetime | None, str] | None,
) -> list[rules.StageRow]:
    minutes = rules.MinuteFacts(
        rows=int(minute["n"]) if minute else 0,
        first_bar=minute["first_bar"] if minute else None,
        first_receipt=minute["first_receipt"] if minute else None,
        collector_symbols=collector_symbols,
    )
    quote_at, quote_source = first_quote if first_quote else (None, "not_read")
    plan = _plan_in_force(plan_rows, start, end)
    stages = {
        "nxt_eligibility": rules.judge_nxt_eligibility(
            spec,
            rules.EligibilityFacts(symbol in universe, universe.get(symbol)),
        ),
        "collection_target": rules.judge_collection_target(spec, minutes, origins),
        "first_minute": rules.judge_first_minute(
            spec, minutes, first_quote_at=quote_at, quote_source=quote_source
        ),
        "candidate_scoring": rules.judge_candidate_scoring(
            sorted(runs, key=lambda r: (r.cutoff_at, r.stored_at)), day_start
        ),
        "level_plan": rules.judge_level_plan(
            plan,
            batch_in_force=bool(batches),
            scoring_rank=_latest_rank(runs),
        ),
        "trigger_order": rules.judge_trigger_order(
            spec,
            plan,
            outcomes.get((spec.name, plan.plan_id)) if plan else None,
            orders,
            start,
            end,
        ),
    }
    ordered = [stages[name] for name in STAGES]
    return [*ordered, rules.verdict(ordered)]


def _plan_in_force(
    plan_rows: Sequence[Mapping[str, Any]], start: datetime, end: datetime
) -> rules.PlanFact | None:
    live = [
        p
        for p in plan_rows
        if p["observed_at"] < end
        and (p["valid_until"] is None or p["valid_until"] > start)
    ]
    if not live:
        return None
    p = max(live, key=lambda r: (r["observed_at"], r["id"]))
    return rules.PlanFact(
        plan_id=p["id"],
        market=p["market"],
        state=p["state"],
        reason_code=p["reason_code"],
        buy_limit_price=reader.decimal_or_none(p["buy_limit_price"]),
        valid_until=p["valid_until"],
        cutoff_at=p["cutoff_at"],
        observed_at=p["observed_at"],
        mock_only=bool(p["mock_only"]),
        scoring_rank=p["rank"],
    )


def _latest_rank(runs: Sequence[rules.ScoringFact]) -> int | None:
    ordered = sorted(runs, key=lambda r: (r.cutoff_at, r.stored_at))
    return ordered[-1].rank if ordered else None

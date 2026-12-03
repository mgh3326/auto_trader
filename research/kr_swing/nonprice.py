"""Point-in-time non-price comparison on the recorded KR swing cohorts."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from statistics import mean, median
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.daily_candles.settlement import KR_DAILY_SETTLEMENT
from app.services.kr_swing.rules import RULE_VERSION
from research.kr_swing.config import HORIZONS

KST = ZoneInfo("Asia/Seoul")
SOURCES = ("dart", "naver_disclosure", "news", "peer_strength", "toss_ai")
Link = Literal["direct", "industry"]
State = Literal["present", "confirmed_none", "not_collected"]
SEED = 0


@dataclass(frozen=True)
class Signal:
    id: int
    session: date
    group: str
    capture: datetime


@dataclass(frozen=True)
class Evidence:
    source: str
    received: datetime
    link: Link | None
    direction: int | None = None
    peer_score: float | None = None


@dataclass(frozen=True)
class Input:
    state: State
    evidence: tuple[Evidence, ...]


def attach(
    signal: Signal,
    evidence: list[Evidence],
    collected: dict[str, datetime],
) -> dict[str, Input]:
    """An empty result needs independent proof of same-day collection."""
    start = datetime.combine(signal.session, datetime.min.time(), tzinfo=KST)
    inputs = {}
    for source in SOURCES:
        eligible = tuple(
            item
            for item in evidence
            if item.source == source and start <= item.received < signal.capture
        )
        finished = collected.get(source)
        if eligible:
            inputs[source] = Input("present", eligible)
        elif finished is not None and start <= finished < signal.capture:
            inputs[source] = Input("confirmed_none", ())
        else:
            inputs[source] = Input("not_collected", ())
    return inputs


def direct_positive(inputs: dict[str, Input]) -> bool:
    return any(
        item.link == "direct" and item.direction == 1
        for value in inputs.values()
        for item in value.evidence
    )


_COHORT = """
    SELECT id, session_date, symbol, grp, capture_time,
           session_date::timestamp AT TIME ZONE 'Asia/Seoul' AS day_start
    FROM research.kr_swing_signals
    WHERE session_date BETWEEN :start AND :end
      AND rule_version = :version AND grp IN ('A', 'B') AND NOT display_only
"""
_SIGNALS = text(_COHORT)
_OUTCOMES = text(f"""
    WITH cohort AS ({_COHORT})
    SELECT o.signal_id, o.kind, o.horizon, o.fill_status, o.net_return,
           o.touch_result, o.mfe, o.mae
    FROM research.kr_swing_outcomes o JOIN cohort s ON s.id = o.signal_id
""")
_EVENTS = text(f"""
    WITH cohort AS ({_COHORT})
    SELECT s.id, e.source, e.first_received_at AS received,
           CASE WHEN e.relevance = 'sector' THEN 'industry'
                WHEN e.relevance = 'direct'
                  OR (e.relevance IS NULL AND e.symbol = s.symbol) THEN 'direct'
           END AS link, NULL AS direction
    FROM cohort s JOIN public.market_events e
      ON (e.symbol = s.symbol OR e.symbols @> ARRAY[s.symbol])
     AND e.market = 'kr' AND e.category = 'disclosure'
     AND e.source IN ('dart', 'naver_disclosure')
     AND e.event_date = s.session_date
     AND e.first_received_at >= s.day_start AND e.first_received_at < s.capture_time
     AND e.created_at < s.capture_time AND e.updated_at < s.capture_time
    UNION ALL
    SELECT s.id, 'news', GREATEST(a.first_received_at, n.first_seen_at AT TIME ZONE 'UTC'),
           CASE WHEN n.updated_at AT TIME ZONE 'UTC' < s.capture_time
                  AND n.judged_at AT TIME ZONE 'UTC' < s.capture_time
                  AND n.status = 'confirmed'
                THEN CASE n.relationship WHEN 'direct' THEN 'direct'
                          WHEN 'material_indirect' THEN 'industry' END
           END,
           sentiment.direction
    FROM cohort s
    JOIN public.symbol_news_relevance n ON n.market = 'kr' AND n.symbol = s.symbol
    JOIN public.news_articles a ON a.id = n.article_id
    LEFT JOIN LATERAL (
        SELECT CASE lower(r.sentiment::text) WHEN 'positive' THEN '1'
                    WHEN 'negative' THEN '-1' WHEN 'neutral' THEN 'NEUTRAL' END AS direction
        FROM public.news_analysis_results r
        WHERE r.article_id = a.id
          AND COALESCE(r.updated_at, r.created_at) AT TIME ZONE 'UTC' < s.capture_time
          AND r.created_at AT TIME ZONE 'UTC' < s.capture_time
        ORDER BY r.created_at DESC, r.id DESC LIMIT 1
    ) sentiment ON a.revised_at IS NULL OR a.revised_at < s.capture_time
    WHERE a.first_received_at >= s.day_start AND a.first_received_at < s.capture_time
      AND n.first_seen_at AT TIME ZONE 'UTC' < s.capture_time
      AND NOT (n.status = 'excluded' AND n.updated_at AT TIME ZONE 'UTC' < s.capture_time)
    UNION ALL
    SELECT s.id, 'toss_ai', t.ingested_at, 'direct', t.signal_direction
    FROM cohort s JOIN public.toss_ai_signals t ON t.symbol = s.symbol
    WHERE t.base_date = s.session_date AND t.ingested_at >= s.day_start
      AND t.ingested_at < s.capture_time
""")
_PARTITIONS = text(f"""
    WITH cohort AS ({_COHORT})
    SELECT s.id, p.source, p.finished_at
    FROM cohort s JOIN public.market_event_ingestion_partitions p
      ON p.partition_date = s.session_date AND p.market = 'kr'
     AND p.source = 'dart' AND p.category = 'disclosure'
     AND p.status = 'succeeded' AND p.event_count > 0
     AND p.finished_at >= s.day_start AND p.finished_at < s.capture_time
    WHERE NOT EXISTS (
        SELECT 1 FROM public.market_events e
        WHERE e.market = p.market AND e.category = p.category AND e.source = p.source
          AND e.event_date = p.partition_date
          AND (e.first_received_at IS NULL OR e.first_received_at < s.capture_time)
          AND (e.symbol = s.symbol OR e.symbols @> ARRAY[s.symbol])
    )
""")


async def read_report(db: AsyncSession, start: date, end: date) -> dict:
    from app.services.candidate_scoring.event_direction import toss_direction
    from app.services.invest_sector_strength import sector_strength_at

    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    params = {"start": start, "end": end, "version": RULE_VERSION}
    rows = (await db.execute(_SIGNALS, params)).all()
    events = defaultdict(list)
    for row in (await db.execute(_EVENTS, params)).all():
        events[row.id].append(
            Evidence(row.source, row.received, row.link, toss_direction(row.direction))
        )

    collected = defaultdict(dict)
    for row in (await db.execute(_PARTITIONS, params)).all():
        collected[row.id][row.source] = row.finished_at

    outcomes = defaultdict(list)
    for row in (await db.execute(_OUTCOMES, params)).all():
        outcomes[row.signal_id].append(row)

    # Group requests sharing a cutoff so the sector projection is read once.
    by_cutoff = defaultdict(list)
    for row in rows:
        by_cutoff[row.capture_time].append(row)
    signals = []
    inputs = {}
    for cutoff, batch in by_cutoff.items():
        settled_batch = [
            row
            for row in batch
            if datetime.combine(row.session_date, KR_DAILY_SETTLEMENT, tzinfo=KST)
            < cutoff
        ]
        snapshot = (
            await sector_strength_at(db, "kr", known_at=cutoff)
            if settled_batch
            else None
        )
        for row in batch:
            signal = Signal(row.id, row.session_date, row.grp, cutoff)
            if snapshot and snapshot.as_of == signal.session and snapshot.event_at:
                point = snapshot.points.get(row.symbol)
            else:
                point = None
            if point is not None:
                # Historical bars can predate this session. The score itself
                # became available only after settlement and the last input.
                received = max(snapshot.event_at, point.observed_at)
                events[row.id].append(
                    Evidence(
                        "peer_strength",
                        received,
                        "industry",
                        peer_score=float(point.score),
                    )
                )
            signals.append(signal)
            inputs[row.id] = attach(signal, events[row.id], collected[row.id])
    return compare(signals, inputs, outcomes)


def _returns(values: list) -> dict:
    return {
        "scored": len(values),
        "mean": float(mean(values)) if values else None,
        "median": float(median(values)) if values else None,
        "positive_share": sum(value > 0 for value in values) / len(values)
        if values
        else None,
    }


def _summarize(signals: list[Signal], outcomes: dict) -> dict:
    rows = [row for signal in signals for row in outcomes.get(signal.id, ())]
    horizons = {}
    for horizon in HORIZONS:
        sample = [
            row for row in rows if row.kind == "horizon" and row.horizon == horizon
        ]
        horizons[horizon] = {
            **_returns(
                [row.net_return for row in sample if row.net_return is not None]
            ),
            "unfilled_gap": sum(row.fill_status == "unfilled_gap" for row in sample),
            "missing_outcome": len(signals) - len(sample),
        }
    touches = [row for row in rows if row.kind == "first_touch"]
    return {
        "signals": len(signals),
        "horizons": horizons,
        "ohlc_first_touch": {
            "counts": dict(Counter(row.touch_result for row in touches)),
            "missing_outcome": len(signals) - len(touches),
            "mfe": _returns([row.mfe for row in touches if row.mfe is not None]),
            "mae": _returns([row.mae for row in touches if row.mae is not None]),
        },
    }


def compare(
    signals: list[Signal], inputs: dict[int, dict[str, Input]], outcomes: dict
) -> dict:
    by_day = defaultdict(list)
    for signal in sorted(signals, key=lambda s: (s.group, s.session, s.id)):
        by_day[signal.group, signal.session].append(signal)

    groups = {}
    for group in ("A", "B"):
        rng = random.Random(SEED)
        baseline, overlay, matched = [], [], []
        for (grp, _), pool in by_day.items():
            if grp != group:
                continue
            selected = [signal for signal in pool if direct_positive(inputs[signal.id])]
            baseline.extend(pool)
            overlay.extend(selected)
            matched.extend(rng.sample(pool, len(selected)))

        coverage = {}
        for source in SOURCES:
            source_inputs = [inputs[signal.id][source] for signal in baseline]
            coverage[source] = {
                state: sum(value.state == state for value in source_inputs)
                for state in ("present", "confirmed_none", "not_collected")
            }
            coverage[source]["direct_positive_signals"] = sum(
                any(
                    item.link == "direct" and item.direction == 1
                    for item in value.evidence
                )
                for value in source_inputs
            )
        groups[group] = {
            "coverage": coverage,
            "price_only": _summarize(baseline, outcomes),
            "direct_positive": _summarize(overlay, outcomes),
            "matched_count": _summarize(matched, outcomes),
        }
    return {"seed": SEED, "groups": groups}


async def _run(start: date, end: date) -> dict:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return await read_report(db, start, end)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    report = parser.add_subparsers(dest="command", required=True).add_parser("report")
    report.add_argument("--from", dest="start", required=True, type=date.fromisoformat)
    report.add_argument("--to", dest="end", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("--from must be on or before --to")
    result = asyncio.run(_run(args.start, args.end))
    print(
        json.dumps(
            {"from": str(args.start), "to": str(args.end), **result}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()

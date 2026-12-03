"""Point-in-time non-price comparison on the recorded KR swing cohorts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, median
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.daily_candles.settlement import KR_DAILY_SETTLEMENT
from app.services.kr_swing.rules import RULE_VERSION
from research.kr_swing.config import HORIZONS
from scripts.ci.experiment_registry_lint import canonical_sha256

KST = ZoneInfo("Asia/Seoul")
SOURCES = ("dart", "naver_disclosure", "news", "peer_strength", "toss_ai")
Link = Literal["direct", "industry"]
State = Literal["present", "confirmed_none", "not_collected"]
SEED = 0
ROOT = Path(__file__).resolve().parents[2]
HYPOTHESIS = "HK-8230-kr-swing-200d"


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
    history_unavailable: bool = False
    observed: datetime | None = None
    ingested: datetime | None = None
    association_unverified: bool = False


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
    day_end = start + timedelta(days=1)
    inputs = {}
    for source in SOURCES:
        eligible = tuple(
            item
            for item in evidence
            if item.source == source
            and start <= item.received < signal.capture
            and (
                source != "toss_ai"
                or (
                    item.received < day_end
                    and item.observed is not None
                    and item.ingested is not None
                    and item.observed < signal.capture
                    and item.ingested < signal.capture
                )
            )
        )
        finished = collected.get(source)
        if any(not item.association_unverified for item in eligible):
            inputs[source] = Input("present", eligible)
        elif finished is not None and start <= finished < signal.capture:
            inputs[source] = Input("confirmed_none", eligible)
        else:
            inputs[source] = Input("not_collected", eligible)
    return inputs


def direct_positive(inputs: dict[str, Input]) -> bool:
    return any(
        not item.association_unverified
        and not item.history_unavailable
        and item.link == "direct"
        and item.direction == 1
        for value in inputs.values()
        for item in value.evidence
    )


_COHORT = """
    SELECT id, session_date, symbol, grp, capture_time,
           session_date::timestamp AT TIME ZONE 'Asia/Seoul' AS day_start,
           (session_date + 1)::timestamp AT TIME ZONE 'Asia/Seoul' AS day_end
    FROM research.kr_swing_signals
    WHERE session_date BETWEEN :start AND :end AND recorded_at < :data_cutoff
      AND rule_version = :version AND grp IN ('A', 'B') AND NOT display_only
"""
_SIGNALS = text(_COHORT)
_OUTCOMES = text(f"""
    WITH cohort AS ({_COHORT})
    SELECT o.signal_id, o.kind, o.horizon, o.fill_status, o.net_return,
           o.touch_result, o.mfe, o.mae
    FROM research.kr_swing_outcomes o JOIN cohort s ON s.id = o.signal_id
    WHERE o.recorded_at < :data_cutoff AND o.evidence_at < :data_cutoff
""")
# DART symbol repair can preserve updated_at. Toss rows do not identify whether
# their direction came from the detail or its feed fallback.
_EVENTS = text(f"""
    WITH cohort AS ({_COHORT})
    SELECT s.id, e.source, e.first_received_at AS received,
           CASE WHEN e.source = 'dart' OR e.updated_at >= s.capture_time THEN NULL
                WHEN e.relevance = 'sector' THEN 'industry'
                WHEN e.relevance = 'direct'
                  OR (e.relevance IS NULL AND e.symbol = s.symbol) THEN 'direct'
           END AS link, NULL AS direction,
           (e.source = 'dart' OR e.updated_at >= s.capture_time) AS history_unavailable,
           NULL::timestamptz AS observed, NULL::timestamptz AS ingested,
           (e.source = 'dart' OR e.updated_at >= s.capture_time) AS association_unverified
    FROM cohort s JOIN public.market_events e
      ON (e.symbol = s.symbol OR e.symbols @> ARRAY[s.symbol])
     AND e.market = 'kr' AND e.category = 'disclosure'
     AND e.source IN ('dart', 'naver_disclosure')
     AND e.event_date = s.session_date
     AND e.first_received_at >= s.day_start AND e.first_received_at < s.capture_time
     AND e.created_at < s.capture_time
    UNION ALL
    SELECT s.id, 'news', GREATEST(a.first_received_at, n.first_seen_at AT TIME ZONE 'UTC'),
           CASE WHEN n.updated_at AT TIME ZONE 'UTC' < s.capture_time
                  AND n.judged_at AT TIME ZONE 'UTC' < s.capture_time
                  AND n.status = 'confirmed'
                THEN CASE n.relationship WHEN 'direct' THEN 'direct'
                          WHEN 'material_indirect' THEN 'industry' END
           END,
           sentiment.direction,
           (n.judged_at IS NOT NULL AND n.updated_at AT TIME ZONE 'UTC' >= s.capture_time)
             OR COALESCE(sentiment.history_unavailable, FALSE),
           NULL::timestamptz, NULL::timestamptz, FALSE
    FROM cohort s
    JOIN public.symbol_news_relevance n ON n.market = 'kr' AND n.symbol = s.symbol
    JOIN public.news_articles a ON a.id = n.article_id
    LEFT JOIN LATERAL (
        SELECT CASE lower(r.sentiment::text) WHEN 'positive' THEN '1'
                    WHEN 'negative' THEN '-1' WHEN 'neutral' THEN 'NEUTRAL' END AS direction,
               COALESCE(r.updated_at AT TIME ZONE 'UTC' >= s.capture_time, FALSE)
                   AS history_unavailable
        FROM public.news_analysis_results r
        WHERE r.article_id = a.id AND r.created_at AT TIME ZONE 'UTC' < s.capture_time
        ORDER BY r.created_at DESC, r.id DESC LIMIT 1
    ) sentiment ON TRUE
    WHERE a.first_received_at >= s.day_start AND a.first_received_at < s.capture_time
      AND n.first_seen_at AT TIME ZONE 'UTC' < s.capture_time
      AND NOT (n.status = 'excluded' AND n.updated_at AT TIME ZONE 'UTC' < s.capture_time)
    UNION ALL
    SELECT s.id, 'toss_ai', t.first_received_at, 'direct', t.signal_direction,
           t.signal_direction IS NOT NULL, t.observed_at, t.ingested_at, FALSE
    FROM cohort s JOIN public.toss_ai_signals t ON t.symbol = s.symbol
    WHERE t.base_date = s.session_date
      AND t.first_received_at >= s.day_start AND t.first_received_at < s.day_end
      AND t.first_received_at < s.capture_time
      AND t.observed_at < s.capture_time AND t.ingested_at < s.capture_time
""")


async def _read_report(
    db: AsyncSession, start: date, end: date, *, data_cutoff: datetime
) -> dict:
    from app.services.candidate_scoring.event_direction import toss_direction
    from app.services.invest_sector_strength import sector_strength_at

    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    params = {
        "start": start,
        "end": end,
        "version": RULE_VERSION,
        "data_cutoff": data_cutoff,
    }
    rows = (await db.execute(_SIGNALS, params)).all()
    events = defaultdict(list)
    for row in (await db.execute(_EVENTS, params)).all():
        events[row.id].append(
            Evidence(
                row.source,
                row.received,
                row.link,
                None if row.history_unavailable else toss_direction(row.direction),
                history_unavailable=row.history_unavailable,
                observed=row.observed,
                ingested=row.ingested,
                association_unverified=row.association_unverified,
            )
        )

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
            inputs[row.id] = attach(signal, events[row.id], {})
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
            coverage[source]["history_unavailable_signals"] = sum(
                any(item.history_unavailable for item in value.evidence)
                for value in source_inputs
            )
            coverage[source]["direct_positive_signals"] = sum(
                any(
                    not item.association_unverified
                    and not item.history_unavailable
                    and item.link == "direct"
                    and item.direction == 1
                    for item in value.evidence
                )
                for value in source_inputs
            )
        groups[group] = {
            "coverage": coverage,
            "overlay_membership_unknown": sum(
                not direct_positive(inputs[signal.id])
                and any(
                    item.history_unavailable
                    for source in ("news", "toss_ai")
                    for item in inputs[signal.id][source].evidence
                )
                for signal in baseline
            ),
            "price_only": _summarize(baseline, outcomes),
            "direct_positive": _summarize(overlay, outcomes),
            "matched_count": _summarize(matched, outcomes),
        }
    return {"seed": SEED, "groups": groups}


class ForwardLookRefused(ValueError):
    pass


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True
    ).stdout


def _require_forward_look(
    start: date, end: date, *, today: date, root: Path
) -> tuple[int, datetime]:
    revision = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    registry = json.loads(
        _git(root, "show", f"{revision}:research/experiments/registry.json")
    )
    hypothesis = next(
        item for item in registry["hypotheses"] if item["id"] == HYPOTHESIS
    )
    manifest = json.loads(_git(root, "show", f"{revision}:{hypothesis['manifest']}"))
    sha = canonical_sha256(manifest)
    test = manifest["splits"]["test"]
    period = test["period"]
    if (
        test["kind"] != "prospective_seal"
        or manifest["hypothesis_id"] != HYPOTHESIS
        or sha != hypothesis["manifest_sha256"]
        or manifest["status"] != "sealed"
        or hypothesis["status"] not in {"sealed", "running", "closed"}
        or not isinstance(period, list)
        or len(period) != 2
    ):
        raise ForwardLookRefused("forward_window_not_frozen")
    window_start, window_end = map(date.fromisoformat, period)
    if not window_start <= start <= end <= window_end < today:
        raise ForwardLookRefused("forward_window_open_or_range_outside")

    marker = f"KR-Swing-Forward-Look: {start.isoformat()}..{end.isoformat()}"
    looks = hypothesis["test_looks"]
    if hypothesis["k"] == len(looks):
        for seq, look in reversed(list(enumerate(looks, 1))):
            look_day = date.fromisoformat(look["at"])
            if (
                look["seq"] != seq
                or look["manifest_sha256"] != sha
                or not window_end < look_day <= today
            ):
                continue
            report = _git(root, "show", f"{revision}:{look['report']}")
            if hashlib.sha256(report).hexdigest() != look["report_sha256"]:
                continue
            lines = set(report.decode().splitlines())
            if {
                marker,
                f"Experiment-Manifest-Sha256: {sha}",
                "Experiment-Test-Look: yes",
            } <= lines:
                return seq, datetime.combine(look_day, datetime.min.time(), tzinfo=KST)
    raise ForwardLookRefused("forward_look_not_registered")


async def _run(start: date, end: date) -> dict:
    seq, cutoff = _require_forward_look(
        start, end, today=datetime.now(KST).date(), root=ROOT
    )

    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        result = await _read_report(db, start, end, data_cutoff=cutoff)
    return {"look": seq, "data_cutoff_exclusive": cutoff.isoformat(), **result}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    report = parser.add_subparsers(dest="command", required=True).add_parser("report")
    report.add_argument("--from", dest="start", required=True, type=date.fromisoformat)
    report.add_argument("--to", dest="end", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("--from must be on or before --to")
    try:
        result = asyncio.run(_run(args.start, args.end))
    except (
        ForwardLookRefused,
        OSError,
        KeyError,
        StopIteration,
        subprocess.CalledProcessError,
        TypeError,
        ValueError,
    ) as exc:
        reason = (
            str(exc) if isinstance(exc, ForwardLookRefused) else "report_unavailable"
        )
        parser.exit(2, f"nonprice report: {reason}\n")
    print(
        json.dumps(
            {"from": str(args.start), "to": str(args.end), **result}, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()

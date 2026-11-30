"""Preview one stored KR candidate bundle against the KRX regular session.

Run with python -m scripts.retro_candidates_day --date D --bundle-id UUID.
DATABASE_URL must identify an authorized PostgreSQL reader.
"""

import argparse
import asyncio
import json
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.daily_plan.bundle import bundle_sha256
from app.services.market_events.session_calendar import regular_session_bounds

KST = ZoneInfo("Asia/Seoul")
BUNDLE = """
SELECT b.body, b.sha256
  FROM review.daily_plan_input_bundles b
  JOIN review.daily_plan_heads h ON h.id = b.head_id
 WHERE b.id = :bundle_id AND h.market = 'kr' AND h.session_date = :day
"""
PLAN = """
WITH published AS (
    SELECT r.symbol, r.action, r.action_basis,
           r.body ->> 'grade_value' AS grade_value,
           r.body ->> 'grade_quality' AS grade_quality,
           r.body ->> 'disposition' AS disposition,
           r.body ->> 'reason_code' AS reason_code,
           v.seq, v.created_at, v.strategy_rule_version, v.kind,
           v.metadata ->> 'trigger_ref' AS trigger_ref,
           v.input_bundle_id, v.input_bundle_sha256
      FROM review.daily_plan_heads h
      JOIN review.daily_plan_versions v ON v.head_id = h.id
      JOIN review.daily_plan_rows r ON r.version_id = v.id
     WHERE h.market = 'kr' AND h.session_date = :day
       AND v.created_at <= :close AND v.kind IN ('premarket', 'event', 'session')
       AND r.market = 'kr' AND r.row_kind = 'candidate' AND r.symbol = ANY(:symbols)
       AND r.body ->> 'venue' = 'KRX' AND r.body ->> 'session' = 'regular'
), baseline AS (
    SELECT DISTINCT ON (symbol) *
      FROM published
     WHERE input_bundle_id = :bundle_id AND input_bundle_sha256 = :sha256
       AND kind = 'premarket' AND created_at <= :open
     ORDER BY symbol, seq DESC
)
SELECT p.symbol, p.action, p.action_basis, p.grade_value, p.grade_quality,
       p.disposition, p.reason_code, p.seq, p.created_at, p.strategy_rule_version,
       p.kind, p.trigger_ref
  FROM published p
  JOIN baseline b ON b.symbol = p.symbol
 WHERE p.seq = b.seq OR (p.seq > b.seq AND p.kind IN ('event', 'session'))
 ORDER BY p.symbol, p.seq
"""
MOVERS = """
SELECT symbol, order_type, snapshot_at, collected_at, rank, change_rate, id
  FROM public.invest_momentum_event_snapshots
 WHERE market = 'kr' AND trading_date = :day AND trade_type = 'KRX'
   AND surface = 'domestic_market_stock_default' AND market_type = 'ALL'
   AND order_type IN ('up', 'down', 'priceTop')
   AND snapshot_at >= :open AND snapshot_at < :close
 ORDER BY snapshot_at, id
"""
DAILY = """
SELECT symbol, time, close, source
  FROM public.kr_candles_1d
 WHERE venue = 'KRX' AND symbol = ANY(:symbols)
   AND ((time >= :prior AND time < :prior_end) OR (time >= :day_start AND time < :day_end))
 ORDER BY symbol, time
"""
MINUTES = """
SELECT b.symbol, b.time_utc AS bar_start, b.time_utc = :close AS auction,
       COALESCE(r.open, b.open) AS open, COALESCE(r.close, b.close) AS close,
       COALESCE(r.low, b.low) AS low, COALESCE(r.high, b.high) AS high
  FROM research.kr_candles_1m b
  LEFT JOIN research.kr_auction_minute_revisions r USING (symbol, venue, time_utc)
 WHERE b.venue = 'KRX' AND b.symbol = ANY(:symbols)
   AND b.time_utc >= :open AND b.time_utc <= :close
   AND (
       (b.session_segment = 'KRX_REGULAR' AND b.time_utc < :close)
       OR (b.time_utc = :close AND (r.revised_at IS NOT NULL OR b.source = 'KIS'))
   )
   AND COALESCE(r.volume, b.volume) > 0
 ORDER BY b.symbol, b.time_utc
"""
TRIGGERS = """
SELECT symbol, 'disclosure' AS kind, first_received_at AS receipt,
       published_at, published_precision, id AS ref, NULL::timestamptz AS available_at,
       'market_events:' || source AS source_name
  FROM public.market_events
 WHERE market = 'kr' AND category = 'disclosure' AND source IN ('dart', 'naver_disclosure')
   AND symbol = ANY(:symbols) AND event_date BETWEEN :prior_day AND :day
   AND (first_received_at < :day_end OR first_received_at IS NULL)
UNION ALL
SELECT s.symbol, 'news', n.first_received_at, n.published_at, n.published_precision, n.id,
       CASE WHEN n.first_received_at IS NOT NULL AND n.revised_at IS NULL
            THEN GREATEST(n.first_received_at, s.first_seen_at AT TIME ZONE 'UTC') END,
       'news_articles'
  FROM public.news_articles n
  JOIN public.symbol_news_relevance s ON s.article_id = n.id
 WHERE s.market = 'kr' AND s.symbol = ANY(:symbols)
   AND s.first_seen_at >= (CAST(:prior AS timestamptz) AT TIME ZONE 'UTC')
   AND s.first_seen_at < (CAST(:day_end AS timestamptz) AT TIME ZONE 'UTC')
   AND (n.first_received_at < :day_end OR n.first_received_at IS NULL)
   AND (s.status <> 'excluded' OR s.judged_at IS NULL
        OR s.judged_at > (CAST(:cutoff AS timestamptz) AT TIME ZONE 'UTC'))
"""


def candidates_in(body):
    return {
        row["symbol"]: row
        for row in body["rows"]
        if row["row_kind"] == "candidate" and row["market"] == "kr"
    }


def select_misses(movers, candidates, count):
    """Take the greatest signed move observed on each regular-session side."""
    result = {}
    for side, sign in (("up", 1), ("down", -1)):
        best = {}
        for row in movers:
            symbol, change = row["symbol"], row["change_rate"]
            if row["order_type"] != side or symbol in candidates or change is None:
                continue
            if sign * change <= 0:
                continue
            key = (-sign * change, row["rank"], row["snapshot_at"], symbol)
            if symbol not in best or key < best[symbol]:
                best[symbol] = key
        for symbol in sorted(best, key=best.__getitem__)[:count]:
            result.setdefault(symbol, []).append(side)
    return result


def disclosure_in_bundle(candidate, event, cutoff):
    """A frozen row binds the source item ID to this symbol by the cutoff."""
    inputs = (candidate or {}).get("ranking_inputs", {})
    disclosures = inputs.get("disclosures", {}).get("items", ())
    return any(
        item["source_name"] == event["source_name"]
        and item["revision_id"].partition(":")[0] == str(event["ref"])
        and isinstance(item["first_observed_at"], str)
        and datetime.fromisoformat(item["first_observed_at"]) <= cutoff
        for item in disclosures
    )


def assemble(body, movers, daily, minutes, events, close, top, plans=()):
    candidates = candidates_in(body)
    plans_by_symbol = defaultdict(list)
    for row in plans:
        plans_by_symbol[row["symbol"]].append(row)
    cutoff = datetime.fromisoformat(body["bundle_closed_at"])
    prior = date.fromisoformat(body["previous_session_date"])
    misses = select_misses(movers, candidates, top)
    daily_by_symbol = defaultdict(dict)
    minutes_by_symbol = defaultdict(list)
    events_by_symbol = defaultdict(list)
    for row in daily:
        daily_by_symbol[row["symbol"]][row["time"].astimezone(KST).date()] = row
    for row in minutes:
        start = row["bar_start"]
        end = start if row["auction"] else start + timedelta(minutes=1)
        minutes_by_symbol[row["symbol"]].append({**row, "bar_end": end})
    for row in events:
        events_by_symbol[row["symbol"]].append(row)
    for row in movers:
        events_by_symbol[row["symbol"]].append(
            {
                "kind": "mover",
                "receipt": row["collected_at"],
                "capture": row["snapshot_at"],
                "ref": row["id"],
                "available_at": row["collected_at"],
            }
        )
    for symbol in sorted(candidates.keys() | misses.keys()):
        candidate = candidates.get(symbol)
        bars = daily_by_symbol[symbol]
        previous = bars.get(prior, {}).get("close")
        current = bars.get(close.astimezone(KST).date(), {}).get("close")
        percent = None
        if previous and current is not None:
            percent = (current / previous - 1) * Decimal(100)
        minute_rows = minutes_by_symbol[symbol]
        first_trade = minute_rows[0] if minute_rows else None
        directions = misses.get(symbol)
        if directions:
            direction = directions[0] if len(directions) == 1 else None
        else:
            direction = "up" if percent and percent > 0 else "down" if percent else None
        # The end of a traded bar proves a directional departure by that time.
        first_move = next(
            (
                row["bar_end"]
                for row in minute_rows
                if previous
                and (
                    (direction == "up" and row["high"] > previous)
                    or (direction == "down" and row["low"] < previous)
                )
            ),
            None,
        )
        triggers = []
        for kind in ("mover", "disclosure", "news"):
            known = [
                row
                for row in events_by_symbol[symbol]
                if row["kind"] == kind and row["receipt"] is not None
            ]
            if not known:
                triggers.append(f"{kind}: first receipt unavailable")
                continue
            first = min(known, key=lambda row: (row["receipt"], row["ref"]))
            label = (
                f"{kind} #{first['ref']} {first['receipt'].astimezone(KST).isoformat()}"
            )
            if kind == "mover":
                label += f" (capture {first['capture'].astimezone(KST).isoformat()})"
            if kind == "news":
                published = first["published_at"]
                precise = first["published_precision"] in {"minute", "second"}
                if first_move and precise and published and published >= first_move:
                    label += " (post-hoc publication)"
                elif first_move and first["receipt"] >= first_move:
                    label += " (post-hoc receipt)"
                else:
                    label += " (move ordering or causal link unproven)"
            triggers.append(label)
        receipts = [
            row["available_at"]
            for row in events_by_symbol[symbol]
            if row["kind"] != "disclosure" and row["available_at"] is not None
        ]
        at_cutoff = any(receipt <= cutoff for receipt in receipts) or any(
            event["kind"] == "disclosure"
            and disclosure_in_bundle(candidate, event, cutoff)
            for event in events_by_symbol[symbol]
        )
        if candidate is None:
            stage = "not_in_candidates"
            basis = "outside stored candidate set"
        else:
            inputs = candidate.get("ranking_inputs")
            plan_rows = plans_by_symbol[symbol]
            plan = plan_rows[0] if plan_rows else None
            revisions = plan_rows[1:]
            basis = "public premarket score unavailable for this bundle"
            if plan:
                grades = {"strong": 1, "neutral": 0, "weak": -1}
                value = grades.get(plan["grade_value"])
                quality = grades.get(plan["grade_quality"])
                if value is not None and quality is not None:
                    basis = (
                        f"published composite {value + quality:+d} "
                        f"(value {plan['grade_value']}, quality {plan['grade_quality']})"
                    )
                published = plan["created_at"].astimezone(KST).isoformat()
                basis += (
                    f" / v{plan['seq']} at {published} ({plan['strategy_rule_version']})"
                    f" / {plan['action']} ({plan['action_basis']})"
                    f" / {plan['disposition'] or 'disposition missing'}"
                    f" / {plan['reason_code'] or 'reason missing'}"
                )
            basis += " / published rank unavailable"
            if inputs:
                basis += " / " + json.dumps(inputs, ensure_ascii=False, sort_keys=True)
            unchanged = False
            if revisions:
                score_fields = (
                    "grade_value",
                    "grade_quality",
                    "action",
                    "disposition",
                    "reason_code",
                )
                original = tuple(plan[field] for field in score_fields)
                changes = [
                    revision
                    for revision in revisions
                    if tuple(revision[field] for field in score_fields) != original
                ]
                if changes:
                    changed = changes[0]
                    when = changed["created_at"].astimezone(KST).isoformat()
                    basis += (
                        f" / first changed revision v{changed['seq']} at {when}"
                        f" ({changed['grade_value']}, {changed['grade_quality']},"
                        f" {changed['action']}, {changed['reason_code']})"
                    )
                else:
                    basis += " / grades and disposition unchanged in stored intraday revisions"
                    unchanged = any(
                        revision["kind"] == "event"
                        and revision["trigger_ref"] == str(event["ref"])
                        and event["kind"] == "disclosure"
                        and event["receipt"] is not None
                        and plan["created_at"]
                        < event["receipt"]
                        <= revision["created_at"]
                        for revision in revisions
                        for event in events_by_symbol[symbol]
                    )
            else:
                basis += " / intraday score revision unavailable"
            if plan and plan["reason_code"] == "dropped_liquidity":
                stage = (
                    "not_executable_price_or_liquidity (published liquidity rejection)"
                )
            elif not inputs or any("unavailable" in value for value in inputs.values()):
                stage = "data_not_collected_or_late (bundle input unavailable)"
            elif unchanged:
                stage = "received_but_no_reaction (recorded revision retained grades and disposition)"
            else:
                stage = "no_evidence_at_time (score reaction and execution evidence unavailable)"
        actual = (
            f"1d close-to-close {percent:+.2f}%"
            if percent is not None
            else "1d close pair unavailable"
        )
        if first_trade:
            last_trade = minute_rows[-1]
            if first_trade["open"] > 0:
                intraday = (last_trade["close"] / first_trade["open"] - 1) * Decimal(
                    100
                )
                actual += f"; stored 1m open-to-last {intraday:+.2f}%"
            first_label = (
                "closing auction at"
                if first_trade["auction"]
                else "first traded minute ended"
            )
            actual += f"; {first_label} {first_trade['bar_end'].astimezone(KST).strftime('%H:%M')}"
        else:
            actual += "; no positive-volume regular 1m bar stored"
        actual += "; executable price/depth unproven"
        next_check = "compare saved score revisions and contemporaneous quote depth"
        if symbol in misses:
            next_check = (
                f"check candidate coverage for observed {'/'.join(misses[symbol])} gap"
            )
        yield (
            "kr / KRX regular",
            symbol,
            basis,
            actual,
            "; ".join(triggers),
            "yes (point-in-time symbol evidence)"
            if at_cutoff
            else (
                "no for recorded receipts; earlier receipt unproven"
                if receipts
                else "unknown (no proven receipt and symbol linkage at cutoff)"
            ),
            stage,
            next_check,
        )


def markdown(rows):
    yield "| Market / session | Symbol | Score / basis | Actual move | Trigger / first receipt (KST) | Knowable at cutoff | Missed stage | Next check |"
    yield "| --- | --- | --- | --- | --- | --- | --- | --- |"
    for row in rows:
        yield (
            "| "
            + " | ".join(cell.replace("|", "&#124;").replace("\n", " ") for cell in row)
            + " |"
        )


async def preview(url, day, bundle_id, top):
    window = regular_session_bounds("kr", day)
    if window is None:
        raise ValueError("regular_session_unavailable")
    opened, closed = window
    if datetime.now(KST) < closed:
        raise ValueError("regular_session_not_closed")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn, conn.begin():
            await conn.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            await conn.execute(text("SET LOCAL statement_timeout = '60s'"))
            params = {
                "day": day,
                "bundle_id": bundle_id,
                "open": opened,
                "close": closed,
            }

            async def read(query):
                return (await conn.execute(text(query), params)).mappings().all()

            stored = await read(BUNDLE)
            if not stored:
                raise ValueError("stored_bundle_not_found")
            body = stored[0]["body"]
            if bundle_sha256(body) != stored[0]["sha256"]:
                raise ValueError("stored_bundle_hash_mismatch")
            params["sha256"] = stored[0]["sha256"]
            cutoff = datetime.fromisoformat(body["bundle_closed_at"])
            if cutoff.tzinfo is None or cutoff.astimezone(KST) != datetime.combine(
                day, time(7, 40), KST
            ):
                raise ValueError("stored_bundle_cutoff_mismatch")
            prior = date.fromisoformat(body["previous_session_date"])
            movers = await read(MOVERS)
            candidates = candidates_in(body)
            params.update(
                cutoff=cutoff,
                symbols=sorted(
                    candidates.keys() | select_misses(movers, candidates, top).keys()
                ),
                prior_day=prior,
                prior=datetime.combine(prior, time.min, KST),
                prior_end=datetime.combine(prior + timedelta(days=1), time.min, KST),
                day_start=datetime.combine(day, time.min, KST),
                day_end=datetime.combine(day + timedelta(days=1), time.min, KST),
            )
            rows = list(
                assemble(
                    body,
                    movers,
                    await read(DAILY),
                    await read(MINUTES),
                    await read(TRIGGERS),
                    closed,
                    top,
                    await read(PLAN),
                )
            )
            return "\n".join(
                [
                    f"# {day} KRX regular candidate retro (preview)",
                    "",
                    f"Stored bundle `{bundle_id}` · SHA-256 `{stored[0]['sha256']}` · cutoff 07:40 KST",
                    "",
                    f"Candidate coverage: {body.get('gap_reason') or 'no gap recorded'}; "
                    f"regular-session ranking snapshots: {len(movers)} rows.",
                    "",
                    *markdown(rows),
                ]
            )
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--bundle-id", type=UUID, required=True)
    parser.add_argument(
        "--top", type=int, default=10, choices=range(1, 51), metavar="1-50"
    )
    args = parser.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("DATABASE_URL is required")
    try:
        print(asyncio.run(preview(url, args.date, args.bundle_id, args.top)))
    except (SQLAlchemyError, OSError) as exc:
        parser.exit(2, f"Database preview failed ({type(exc).__name__})\n")
    except ValueError as exc:
        parser.exit(
            2,
            f"Preview refused ({str(exc) if str(exc).startswith(('regular_session_', 'stored_bundle_')) else type(exc).__name__})\n",
        )


if __name__ == "__main__":
    main()

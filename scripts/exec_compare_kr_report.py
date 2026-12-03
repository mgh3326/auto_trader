"""KIS NXT 호가 테이프의 지정가 실행 비교와 결과 집계."""

import argparse
import asyncio
import gzip
import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

from pandas import Timestamp

from app.services.kr_session_replay.book_tape import tape_files
from app.services.kr_session_replay.exec_compare import (
    ARMS,
    STRATEGY,
    Entry,
    arm_expiry,
    outcome,
    replay,
)
from app.services.kr_session_replay.fill_check import comparison_book_line
from app.services.kr_session_replay.model import QuoteTape
from app.services.kr_session_replay.segments import at_kst, kst

METRICS = ("missed_close", "missed_d1", "drift_5m", "drift_30m", "drift_close")
NXT_WINDOWS = {"nxt_pre": (time(8), time(8, 50)), "nxt_after": (time(15, 40), time(20))}


def comparison_tape(root: Path, day: date, symbol: str) -> QuoteTape:
    files = tape_files(root, day)
    uncertain = False
    snapshots = []
    resyncs = []
    rejected = []
    for path in files:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                checked = comparison_book_line(line, day, symbol)
                uncertain |= checked.untimed_gap
                snapshots.extend(checked.quotes)
                if checked.resync_at is not None:
                    resyncs.append(checked.resync_at)
                if checked.rejected_at is not None:
                    rejected.append(checked.rejected_at)
    return QuoteTape(
        status="available" if files else "none",
        reason=None if files else "no_book_tape_file",
        quotes=tuple(snapshots),
        resyncs=tuple(sorted(resyncs)),
        evidence={
            "untimed_comparison_gap": uncertain,
            "comparison_rejected_at": tuple(rejected),
        },
    )


def replay_file(plan_path: Path, tape_root: Path, session: str) -> list[dict]:
    plan = json.loads(plan_path.read_text())
    entry = Entry(
        plan["plan_id"],
        plan["symbol"],
        Decimal(plan["price"]),
        Decimal(plan["upper"]),
        Timestamp(plan["decided_at"]),
        Timestamp(plan["expires_at"]),
    )
    if any(t.utcoffset() is None for t in (entry.decided_at, entry.expires_at)):
        raise ValueError("시간대가 포함된 시각이 필요합니다")
    day = kst(entry.decided_at).date()
    opens, closes = (at_kst(day, t) for t in NXT_WINDOWS[session])
    expiry = arm_expiry(entry, closes)
    tape = comparison_tape(tape_root, day, entry.symbol)
    ask, checks = replay(
        entry, tape, opens_at=opens, closes_at=closes, observed_at=datetime.now(UTC)
    )
    return [
        {
            "strategy": STRATEGY,
            "plan_id": entry.plan_id,
            "symbol": entry.symbol,
            "venue": session,
            "arm": arm,
            "limit": price,
            "decision_price": ask,
            "decided_at": entry.decided_at.isoformat(),
            "expires_at": expiry.isoformat(),
            "expiry_clipped": expiry < entry.expires_at,
            "closes_at": closes.isoformat(),
            "status": check.status,
            "reason": check.reason,
            "fill_at": check.fill.at.isoformat() if check.fill else None,
            "fill_price": check.fill.price if check.fill else None,
            "unobserved_before_fill": check.unobserved_before_fill,
        }
        for arm, (price, check) in zip(ARMS, checks, strict=True)
    ]


def aggregate(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[row["venue"], row["arm"]].append(row)
    result = []
    for (venue, arm), group in sorted(groups.items()):
        counts = Counter(row["status"] for row in group)
        filled, unfilled = counts["fillable"], counts["not_fillable"]
        known = filled + unfilled
        metrics = {}
        for metric in METRICS:
            values = [
                Decimal(row[metric]) for row in group if row.get(metric) is not None
            ]
            metrics[metric] = {
                "n": len(values),
                "mean_krw": sum(values) / len(values) if values else None,
            }
        result.append(
            {
                "venue": venue,
                "arm": arm,
                "filled": filled,
                "unfilled": unfilled,
                "undeterminable": counts["undeterminable"],
                "fill_rate": Decimal(filled) / known if known else None,
                "metrics": metrics,
            }
        )
    return result


async def read_rows(replay_rows: list[dict]) -> list[dict]:
    from app.core.db import AsyncSessionLocal
    from app.services.kr_session_replay.reader import minute_bars, official_closes
    from app.services.market_events.session_calendar import next_trading_session

    result = []
    async with AsyncSessionLocal() as db:
        for row in replay_rows:
            day = kst(datetime.fromisoformat(row["decided_at"])).date()
            symbol = row["symbol"]
            bars = (await minute_bars(db, [symbol], day))[symbol]
            next_day = next_trading_session("kr", day)
            next_rows = (
                await official_closes(db, [symbol], next_day) if next_day else {}
            )
            next_close = next_rows.get(symbol)
            fill_at = row["fill_at"] if not row["unobserved_before_fill"] else None
            fill_price = row["fill_price"] if fill_at else None
            result.append(
                {
                    **row,
                    **outcome(
                        status=row["status"],
                        decision_price=Decimal(row["decision_price"])
                        if row["decision_price"] is not None
                        else None,
                        fill_at=Timestamp(fill_at) if fill_at else None,
                        fill_price=Decimal(fill_price)
                        if fill_price is not None
                        else None,
                        bars=bars,
                        closes_at=datetime.fromisoformat(row["closes_at"]),
                        next_close=next_close.close if next_close else None,
                    ),
                }
            )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--replay-jsonl", type=Path, action="append")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--tape-root", type=Path)
    parser.add_argument("--session", choices=NXT_WINDOWS)
    parser.add_argument("--with-minutes", action="store_true")
    args = parser.parse_args(argv)
    if args.replay:
        if args.with_minutes or not all((args.plan, args.tape_root, args.session)):
            parser.error("--replay에는 --plan, --tape-root, --session이 필요합니다")
        try:
            rows = replay_file(args.plan, args.tape_root, args.session)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(str(exc))
        for row in rows:
            print(json.dumps(row, default=str, ensure_ascii=False))
        return 0

    rows = [
        json.loads(line)
        for path in args.replay_jsonl
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    if args.with_minutes:
        rows = asyncio.run(read_rows(rows))
    print(
        json.dumps(
            {
                "description": "동일 신호의 두 arm은 실행 비교이며 독립 수익률 표본이 아닙니다.",
                "groups": aggregate(rows),
                "orders": rows,
            },
            default=str,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

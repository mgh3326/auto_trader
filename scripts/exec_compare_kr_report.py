"""실행 비교 결과를 세션과 arm별로 집계합니다."""

import argparse
import asyncio
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app.services.kr_session_replay.exec_compare import outcome
from app.services.kr_session_replay.segments import kst
from scripts.exec_compare_kr_mock import emit, observed_rows

METRICS = ("missed_close", "missed_d1", "drift_5m", "drift_30m", "drift_close")


def aggregate(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[row["venue"], row["arm"]].append(row)
    result = []
    for (venue, arm), group in sorted(groups.items()):
        counts = Counter(row["status"] for row in group)
        filled, unfilled = counts["fillable"], counts["not_fillable"]
        known = filled + unfilled
        timing_unknown = sum(row.get("fill_timing_unknown") is True for row in group)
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
                "not_dispatched": counts["not_dispatched"],
                "fill_timing_unknown": timing_unknown,
                "fill_rate": Decimal(filled) / known
                if known and not timing_unknown
                else None,
                "metrics": metrics,
            }
        )
    return result


async def read_rows(args: argparse.Namespace, replay_rows: list[dict]) -> list[dict]:
    from app.core.db import AsyncSessionLocal
    from app.services.kr_session_replay.reader import minute_bars, official_closes
    from app.services.market_events.session_calendar import next_trading_session

    rows = list(replay_rows)
    async with AsyncSessionLocal() as db:
        if args.journal is not None:
            with closing(
                sqlite3.connect(args.journal.resolve().as_uri() + "?mode=ro", uri=True)
            ) as journal:
                rows += await observed_rows(db, journal)
        if args.with_minutes:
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
                row.update(
                    outcome(
                        status=row["status"],
                        decision_price=Decimal(row["decision_price"])
                        if row["decision_price"]
                        else None,
                        fill_at=datetime.fromisoformat(fill_at) if fill_at else None,
                        fill_price=Decimal(fill_price)
                        if fill_price is not None
                        else None,
                        bars=bars,
                        venue="NTX",
                        closes_at=datetime.fromisoformat(row["closes_at"]),
                        next_close=next_close.close if next_close else None,
                    )
                )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--replay-jsonl", type=Path, action="append", default=[])
    parser.add_argument("--with-minutes", action="store_true")
    args = parser.parse_args(argv)
    if args.journal is None and not args.replay_jsonl:
        parser.error("--journal 또는 --replay-jsonl을 지정하세요")
    rows = [
        json.loads(line)
        for path in args.replay_jsonl
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    if args.journal is not None or args.with_minutes:
        rows = asyncio.run(read_rows(args, rows))
    emit(
        {
            "description": "동일 신호의 두 arm은 실행 비교이며 독립 수익률 표본이 아닙니다.",
            "groups": aggregate(rows),
            "orders": rows,
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

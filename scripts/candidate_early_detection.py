"""Preview, append, label, or report hk 7457 candidate early detections."""

import argparse
import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

from app.services.candidate_scoring import early_store
from app.services.candidate_scoring.early_detection import (
    detection_rows,
    label_rows,
    lock_market,
)
from app.services.candidate_scoring.early_rules import PAIR_MINUTES
from app.services.candidate_scoring.policy import DEFAULT_CONFIG, MARKETS, load_policy


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    detect = actions.add_parser("detect")
    detect.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    detect.add_argument(
        "--pair-minutes",
        type=int,
        choices=range(1, 61),
        default=PAIR_MINUTES,
        metavar="1..60",
    )
    label = actions.add_parser("label")
    report = actions.add_parser("report")
    for action in (detect, label, report):
        action.add_argument("--market", choices=MARKETS, required=True)
    for action in (label, report):
        action.add_argument("--day", type=date.fromisoformat, required=True)
    for action in (detect, label):
        action.add_argument(
            "--apply",
            action="store_true",
            help="append rows (default is read-only preview)",
        )
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        if args.action == "report":
            return {
                "market": args.market,
                "day": args.day,
                "detections": await early_store.report(db, args.market, args.day),
            }
        if args.apply:
            await lock_market(db, args.market)
        as_of = datetime.now(UTC)
        if args.action == "detect":
            rows = await detection_rows(
                db, args.market, as_of, load_policy(args.config), args.pair_minutes
            )
            append = early_store.append_detections
        else:
            rows = await label_rows(db, args.market, args.day, as_of)
            append = early_store.append_labels
        if args.apply:
            inserted = await append(db, rows)
            await db.commit()
            return {
                "as_of": as_of,
                "dry_run": False,
                "proposed": len(rows),
                "inserted": inserted,
            }
        return {
            "as_of": as_of,
            "dry_run": True,
            "proposed": len(rows),
            "inserted": 0,
            "rows": rows,
        }


def main() -> None:
    print(
        json.dumps(
            asyncio.run(run(parse_args())), default=str, ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()

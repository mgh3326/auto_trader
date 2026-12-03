"""Read-only: the mock account's orderable cash next to the local reservation (hk 8061).

    DATABASE_URL=<read dsn> uv run python -m scripts.level_plan_reservation_check \
        --state before_submit [--previous snapshot.json] [--out new_snapshot.json]

Run it at the four points of a mock buy — ``before_submit``, ``after_accept``,
``after_partial_fill``, ``after_cancel`` — and keep each ``--out`` file; the next run
reads the one before it as ``--previous`` and prints the change in cash, in the
reservation and in what is left to fund from, so the design session can see whether
the broker's own figure already nets an accepted order.

It reads: the mock account's ``inquire-balance`` (a balance read, ``is_mock=True``
fixed), and the E1 journal and kis_mock ledger in READ ONLY transactions. It takes no
account lock, stores no intent, writes no decision row and sends no order. Exit codes:
0 snapshot taken, 1 the broker's cash was unknown (the reservation is still printed),
2 unusable arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.execution_intent_gateway.level_plan_reservation_check import (
    STATES,
    compare,
    take_snapshot,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", required=True, choices=STATES)
    parser.add_argument(
        "--previous", type=Path, help="the snapshot file of the step before this one"
    )
    parser.add_argument(
        "--out", type=Path, help="write the snapshot here; an existing file is refused"
    )
    return parser


async def _snapshot(state: str) -> dict[str, Any]:
    from app.core.db import AsyncSessionLocal
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        KisMockCashReader,
    )
    from app.services.execution_intent_gateway.level_plan_source import (
        SqlLevelPlanSource,
    )
    from app.services.execution_intent_gateway.query import SqlLedgerEvidenceReader

    snapshot = await take_snapshot(
        SqlLevelPlanSource(AsyncSessionLocal),
        SqlLedgerEvidenceReader(AsyncSessionLocal),
        KisMockCashReader(),
        state=state,
        now=datetime.now(UTC),
    )
    return snapshot.as_dict()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    previous: dict[str, Any] | None = None
    if args.previous is not None:
        try:
            previous = json.loads(args.previous.read_text())
        except (OSError, ValueError) as exc:
            print(f"cannot read --previous: {type(exc).__name__}", file=sys.stderr)
            return 2
        if not isinstance(previous, dict):
            print("--previous is not a snapshot", file=sys.stderr)
            return 2
    if args.out is not None and args.out.exists():
        print("--out exists; refusing to overwrite", file=sys.stderr)
        return 2

    snapshot = asyncio.run(_snapshot(args.state))
    report: dict[str, Any] = {"snapshot": snapshot}
    if previous is not None:
        report["change"] = compare(previous, snapshot)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out is not None:
        with args.out.open("x") as handle:
            handle.write(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
    print(text)
    return 1 if snapshot["cash_krw"] is None else 0


if __name__ == "__main__":
    raise SystemExit(main())

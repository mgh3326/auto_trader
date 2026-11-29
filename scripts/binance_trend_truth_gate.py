"""Read-only TREND-TSMOM-v1 account truth gate. Run before the first runner start.

Reads the Futures Demo account (signed GETs only) and the trend state tables
(SELECT only), then prints one JSON verdict. Exit 0 = PASS, 2 = FAIL. It never
sends an order, changes leverage or margin, or writes any row. The gate has no
Binance write path; ``test_truth_gate.py`` pins that with an AST test.

The ``income`` block is evidence, not a check: per-position funding fee,
commission and realized PnL summed from the stored USD-M demo income rows
(``review.binance_usdm_income``, populated by ``scripts/binance_trend_income.py``).
It never affects the verdict; a read failure degrades to ``{"error": ...}``.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import json
import os
from typing import Any

from app.core.db import AsyncSessionLocal
from app.services.brokers.binance.trend.executor import TrendDemoClient
from app.services.brokers.binance.trend.state import TrendStateService
from app.services.brokers.binance.trend.truth_gate import run_truth_gate
from app.services.brokers.binance.usdm_income.attribution import (
    attribute_records,
    summarize_positions,
)
from app.services.brokers.binance.usdm_income.store import list_income_records
from app.services.brokers.binance.usdm_income.types import (
    HoldingWindow,
    income_summary_to_json,
)


def _guard_cli(args: argparse.Namespace) -> None:
    if not args.confirm_demo:
        raise SystemExit("TREND truth gate requires --confirm-demo for every run")
    if os.environ.get("BINANCE_TREND_DEMO_ENABLED") != "true":
        raise SystemExit("BINANCE_TREND_DEMO_ENABLED must be true")
    if os.environ.get("BINANCE_FUTURES_DEMO_ENABLED") != "true":
        raise SystemExit("BINANCE_FUTURES_DEMO_ENABLED must be true")


#: Bound on the optional income evidence reads: a locked
#: ``review.binance_usdm_income`` must degrade to ``{"error": ...}``, never
#: block the gate verdict.
_INCOME_EVIDENCE_TIMEOUT_S = 10.0


async def _income_evidence(*, state: TrendStateService) -> dict[str, Any]:
    """Per-position funding/commission from stored income rows (SELECT only).

    Attribution is re-derived at read time against the windows proven now —
    stored ``signal_key``/``attribution`` columns are first-observation
    evidence only, and the table is append-only. Exception class names only —
    a collaborator's message may carry a signed URL, and evidence must never
    flip the gate verdict.
    """
    try:
        async with asyncio.timeout(_INCOME_EVIDENCE_TIMEOUT_S):
            snapshots = await state.list_held_signal_windows()
            windows = [
                HoldingWindow(
                    signal_key=snapshot.signal_key,
                    symbol=snapshot.symbol,
                    side=snapshot.side,
                    entered_at=snapshot.entered_at,
                    exit_at=snapshot.exit_at,
                )
                for snapshot in snapshots
            ]
            records = await list_income_records(AsyncSessionLocal)
    except Exception as exc:  # noqa: BLE001 - evidence must not gate
        return {"error": type(exc).__name__}
    summary = income_summary_to_json(
        summarize_positions(attribute_records(records, windows), windows)
    )
    return {"windows": len(windows), "rows": len(records), **summary}


async def _run(args: argparse.Namespace) -> int:
    _guard_cli(args)
    client = TrendDemoClient.from_env()
    state = TrendStateService(AsyncSessionLocal)
    try:
        report = await run_truth_gate(client=client, state=state)
        income = await _income_evidence(state=state)
    finally:
        await client.aclose()
    print(
        json.dumps(
            {
                "event": "trend_truth_gate",
                "verdict": report.verdict,
                "checked_at": dt.datetime.now(dt.UTC).isoformat(),
                "checks": [dataclasses.asdict(check) for check in report.checks],
                "income": income,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return 0 if report.verdict == "PASS" else 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only TREND account truth gate")
    parser.add_argument("--confirm-demo", action="store_true")
    return parser


def main() -> None:
    args = _parser().parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()

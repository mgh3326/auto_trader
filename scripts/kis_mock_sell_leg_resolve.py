"""One-time cleanup of stuck KIS mock executor sell legs (hk 9179).

Preview by default: it reads and prints, and writes nothing. ``--commit`` journals only
what the stored journal row, the mock order ledger and one complete balance read prove,
through ``MockStrategyRecorder``. It never sends, cancels or amends an order.

    python -m scripts.kis_mock_sell_leg_resolve [--legs CLIENT_ID ...] [--commit]

Preview and ``--commit`` both read the journal and the mock order ledger, so both
need a database session (``DATABASE_URL``), the executor gate and the KIS mock
settings. A leg it refuses stays unresolved, with the reason and the values read.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.services.level_plan_mock_executor.constants import (
    VENUE_KIS_MOCK,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.journal import is_executor_leg
from app.services.level_plan_mock_executor.kis_adapter import (
    UNRESOLVED_STATUSES,
    KisMockLimitAdapter,
    SellJudgement,
    build_kis_mock_adapter,
)
from app.services.mock_strategy.recorder import MockStrategyRecorder

SELL_LEGS = ("target", "stop")


def _is_unresolved_sell(row: Any) -> bool:
    return (
        is_executor_leg(row)
        and row.meta["leg"] in SELL_LEGS
        and row.status in UNRESOLVED_STATUSES
    )


async def _commit(recorder: Any, judgement: SellJudgement, row: Any) -> None:
    evidence = judgement.evidence
    assert evidence is not None
    filled = str(evidence.filled_qty)
    now = datetime.now(UTC).isoformat()
    first_observation = {}
    if (
        row.meta["leg"] == "stop"
        and evidence.filled_qty > 0
        and not row.meta.get("first_stop_fill_observed_at")
    ):
        first_observation["first_stop_fill_observed_at"] = (
            row.meta.get("fill_observed_at") or now
        )
    await recorder.update(
        judgement.client_order_id,
        status="filled" if evidence.filled_qty else "canceled",
        broker_order_id=evidence.broker_order_id,
        exit_price=evidence.price,
        meta={
            "filled_qty": filled,
            "net_qty": filled,
            "broker_status": evidence.status,
            "terminal": True,
            "evidence_basis": evidence.basis,
            "resolved_by": "kis_mock_sell_leg_resolve",
            "resolved_at": now,
            **({"fill_observed_at": now} if evidence.filled_qty else {}),
            **first_observation,
        },
    )


async def resolve(
    adapter: KisMockLimitAdapter,
    recorder: Any,
    *,
    commit: bool,
    legs: Sequence[str] = (),
) -> dict[str, object]:
    """Judge each leg from one journal snapshot, then journal the proven ones.

    Every leg is judged against the journal as it was at the start, so a preview
    and a commit reach the same verdicts. All reads happen before the first
    write: a read that aborts leaves the journal untouched, and a failed write is
    reported per leg.
    """
    lock = (
        recorder.account_lock(venue=VENUE_KIS_MOCK, account_ref=adapter.account_ref)
        if commit
        else nullcontext()
    )
    async with lock:
        rows = await recorder.list_orders(
            venue=VENUE_KIS_MOCK, account_ref=adapter.account_ref
        )
        adapter.observe_journal(rows)
        by_id = {row.client_order_id: row for row in rows}
        wanted = list(dict.fromkeys(legs)) or [
            row.client_order_id for row in rows if _is_unresolved_sell(row)
        ]
        report: list[dict[str, object]] = []
        proven: list[tuple[dict[str, object], SellJudgement]] = []
        for client_order_id in wanted:
            row = by_id.get(client_order_id)
            if row is None or not is_executor_leg(row):
                report.append(
                    {"client_order_id": client_order_id, "refusal": "leg_not_found"}
                )
                continue
            judgement = await adapter.judge_unresolved_sell(
                client_order_id,
                qty=row.qty,
                price=Decimal(row.meta["limit_price"]),
            )
            evidence = judgement.evidence
            entry: dict[str, object] = {
                "client_order_id": client_order_id,
                "leg": row.meta["leg"],
                "refusal": judgement.refusal,
                "facts": dict(judgement.facts),
            }
            if evidence is not None:
                entry.update(
                    outcome=evidence.status,
                    filled_qty=str(evidence.filled_qty),
                    price=None if evidence.price is None else str(evidence.price),
                    evidence_basis=evidence.basis,
                )
                proven.append((entry, judgement))
            report.append(entry)
        for entry, judgement in proven if commit else []:
            try:
                await _commit(recorder, judgement, by_id[judgement.client_order_id])
            except Exception as exc:  # the report must still say what was written
                entry.update(written=False, write_error=type(exc).__name__)
            else:
                entry["written"] = True
    return {
        "mode": "commit" if commit else "preview",
        "legs": report,
        "resolvable": sum(1 for e in report if e["refusal"] is None),
        "refused": sum(1 for e in report if e["refusal"] is not None),
        "write_errors": sum(1 for e in report if "write_error" in e),
    }


async def run(*, commit: bool, legs: Sequence[str] = ()) -> dict[str, object]:
    require_executor_enabled()
    assert_limits_locked()
    # confirm=False: the adapter's order gates refuse every place and cancel.
    adapter = await build_kis_mock_adapter(confirm=False, read_only=True)
    try:
        report = await resolve(
            adapter, MockStrategyRecorder(), commit=commit, legs=legs
        )
    except BaseException:
        with suppress(Exception):  # the first failure is the one to report
            await adapter.aclose()
        raise
    try:
        await adapter.aclose()
    except Exception as exc:  # the journal may already be written: keep the report
        report["cleanup_error"] = type(exc).__name__
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--commit", action="store_true", help="journal the proven outcomes"
    )
    parser.add_argument(
        "--legs",
        nargs="+",
        default=[],
        metavar="CLIENT_ORDER_ID",
        help="judge only these legs (default: every unresolved sell leg)",
    )
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run(commit=args.commit, legs=args.legs))
    except ValueError as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}))
        return 2
    print(json.dumps(report, default=str, ensure_ascii=False))
    failed = report["refused"] or report["write_errors"] or "cleanup_error" in report
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

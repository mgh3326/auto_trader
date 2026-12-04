"""Scheduleless Toss reconciliation; preview unless explicitly applied.

Exit codes:
    0  - run completed, no row needs a person
    2  - activation gate refused, no run
    3  - run completed, but rows need a person (deferred fill booking,
         manual-review or unconfirmed rows, dry-run would_* previews)
    4  - run failed or is incomplete (kernel error, truncated scan, sweep or
         projection repair failure, batch build error, or a row with error)
"""

import argparse
import asyncio
import json

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.mcp_server.tooling.toss_live_ledger import toss_reconcile_orders_impl
from app.services.toss_live_order_ledger_service import TossLiveOrderLedgerService


def _failure_conditions(result: dict) -> list[str]:
    conditions: list[str] = []
    if not result.get("success"):
        conditions.append("success_false")
    if result.get("error") is not None:
        conditions.append("kernel_error")
    if (result.get("candidate_scan") or {}).get("truncated"):
        conditions.append("candidate_scan_truncated")
    if (result.get("proposal_rung_sweep") or {}).get("error") is not None:
        conditions.append("proposal_rung_sweep_error")
    if (result.get("proposal_projection_repair") or {}).get("failed", 0) > 0:
        conditions.append("projection_repair_failed")
    if result.get("batch_build_error") is not None:
        conditions.append("batch_build_error")
    if any(row.get("error") is not None for row in result.get("reconciled", [])):
        conditions.append("row_error")
    return conditions


def _clean(row: dict, *, apply: bool) -> bool:
    action = row.get("action", "")
    if row.get("requires_manual_review") or row.get("reason_code") == "not_found":
        return False
    return action in {"noop_pending", "noop_terminal"} or (
        apply and (action.startswith("marked_") or action == "booked")
    )


async def _run(*, apply: bool, terminal_only: bool) -> int:
    result = await toss_reconcile_orders_impl(
        dry_run=not apply, scope="terminal_only" if terminal_only else "full"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    conditions = _failure_conditions(result)
    if conditions:
        print(f"실패: 대사 실행이 완료되지 않았다 (조건: {', '.join(conditions)})")
        return 4
    if not all(_clean(row, apply=apply) for row in result.get("reconciled", [])):
        print("WARNING: reconciliation requires attention")
        return 3
    return 0


async def _refresh_mismatched_evidence(*, apply: bool) -> int:
    """hk 8354: reopen rows a pre-hk-8354 pass closed with another order's detail.

    Before hk 8354 the reconcile kernel could store order B's terminal snapshot on
    order A's row; ``list_open`` never re-selects a closed row, so the issuer kept
    refusing A's symbol forever. This finds those rows (a stored snapshot whose
    ``orderId`` differs from the row's broker order id, no booked fill) and, with
    ``--apply``, returns them to ``accepted`` so the next reconcile pass refetches
    the correct detail. The preview never writes.
    """
    async with AsyncSessionLocal() as db:
        service = TossLiveOrderLedgerService(db)
        rows = await service.find_mismatched_evidence_rows()
        found = [
            {
                "ledger_id": row.id,
                "order_id": row.broker_order_id,
                "symbol": row.symbol,
                "status": row.status,
            }
            for row in rows
        ]
        # hk 8354: a row whose wrong snapshot already closed its proposal rung is
        # not reopened — the rung would stay cancelled while the ledger refetches a
        # fill, and the correction is rejected. Surface it for a person instead.
        needs_person = (
            await service.mismatched_rows_with_linked_rung(
                ledger_ids=[row["ledger_id"] for row in found]
            )
            if rows
            else []
        )
        blocked = {item["ledger_id"] for item in needs_person}
        reopenable = [row for row in found if row["ledger_id"] not in blocked]
        reopened = 0
        if apply and reopenable:
            reopened = await service.reopen_mismatched_evidence_rows(
                ledger_ids=[row["ledger_id"] for row in reopenable]
            )
    print(
        json.dumps(
            {
                "preview": not apply,
                "mismatched": found,
                "needs_manual_rung_recovery": needs_person,
                "reopened": reopened,
                "next": "run the reconcile again so the refetch lands",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if needs_person:
        print(
            "WARNING: a mismatched row already closed its proposal rung; "
            "manual recovery is required"
        )
        return 3
    if found and not apply:
        print("WARNING: rows need --apply to be reopened")
        return 3
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI shape.

    ``--apply`` is deliberately **not** in the scope group: it is the only way to
    write, and the documented repair is ``--refresh-mismatched-evidence --apply``.
    The two scopes stay mutually exclusive.
    """
    parser = argparse.ArgumentParser(description="Toss live order reconciliation")
    parser.add_argument(
        "--apply", action="store_true", help="write (with a scope flag below)"
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--apply-terminal-only", action="store_true")
    scope.add_argument(
        "--refresh-mismatched-evidence",
        action="store_true",
        help="hk 8354: reopen rows closed with an unproven order's detail "
        "(preview unless --apply)",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.refresh_mismatched_evidence:
        if args.apply and not (
            settings.TOSS_LIVE_AUTO_RECONCILE_ENABLED
            and settings.TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED
        ):
            print(
                "--refresh-mismatched-evidence --apply requires "
                "TOSS_LIVE_AUTO_RECONCILE_ENABLED and "
                "TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED"
            )
            return 2
        return asyncio.run(_refresh_mismatched_evidence(apply=args.apply))
    if (
        args.apply_terminal_only
        and settings.TOSS_TERMINAL_AUTO_RECONCILE_ENABLED is not True
    ):
        print("--apply-terminal-only requires TOSS_TERMINAL_AUTO_RECONCILE_ENABLED")
        return 2
    if args.apply and not (
        settings.TOSS_LIVE_AUTO_RECONCILE_ENABLED
        and settings.TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED
    ):
        print(
            "--apply requires TOSS_LIVE_AUTO_RECONCILE_ENABLED and TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED"
        )
        return 2
    return asyncio.run(
        _run(
            apply=args.apply or args.apply_terminal_only,
            terminal_only=args.apply_terminal_only,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())

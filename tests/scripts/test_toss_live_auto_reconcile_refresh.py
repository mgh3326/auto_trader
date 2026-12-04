# tests/scripts/test_toss_live_auto_reconcile_refresh.py
"""hk 8354 round 4: the mismatched-evidence repair lever.

``--apply`` used to sit in the same argparse group as the scope flags, so the
documented repair (``--refresh-mismatched-evidence --apply``) died with a usage
error instead of running. A row whose wrong snapshot already closed its proposal
rung must also not be reopened silently: the rung would stay cancelled while the
ledger refetches a fill, and that correction is rejected.
"""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import scripts.toss_live_auto_reconcile as cli


def test_refresh_accepts_apply_alongside_the_scope_flag():
    """The repair command parses: --apply is not mutually exclusive with scope."""
    args = cli.build_parser().parse_args(
        ["--refresh-mismatched-evidence", "--apply"]
    )
    assert (args.refresh_mismatched_evidence, args.apply) == (True, True)


def test_the_scope_flags_stay_mutually_exclusive():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(
            ["--apply-terminal-only", "--refresh-mismatched-evidence"]
        )


def test_refresh_with_apply_reaches_the_gates(monkeypatch):
    """--refresh-mismatched-evidence --apply must not be a usage error."""
    monkeypatch.setattr(sys, "argv", ["x", "--refresh-mismatched-evidence", "--apply"])
    monkeypatch.setattr(cli.settings, "TOSS_LIVE_AUTO_RECONCILE_ENABLED", False)
    monkeypatch.setattr(cli.settings, "TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED", False)
    assert cli.main() == 2


@pytest.mark.asyncio
async def test_a_row_with_a_closed_proposal_rung_is_reported_not_reopened():
    service = MagicMock()
    service.find_mismatched_evidence_rows = AsyncMock(
        return_value=[
            MagicMock(id=1, broker_order_id="A-1", symbol="AAPL", status="cancelled"),
            MagicMock(id=2, broker_order_id="A-2", symbol="MSFT", status="cancelled"),
        ]
    )
    service.mismatched_rows_with_linked_rung = AsyncMock(
        return_value=[{"ledger_id": 1, "reason": "linked_rung_terminal"}]
    )
    service.reopen_mismatched_evidence_rows = AsyncMock(return_value=1)

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    with patch.object(cli, "AsyncSessionLocal", return_value=session), patch.object(
        cli, "TossLiveOrderLedgerService", return_value=service
    ):
        code = await cli._refresh_mismatched_evidence(apply=True)

    # Only the reopenable row is written; the linked-rung row needs a person.
    assert service.reopen_mismatched_evidence_rows.await_args.kwargs["ledger_ids"] == [2]
    assert code == 3

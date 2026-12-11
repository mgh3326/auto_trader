"""CI PostgreSQL check that the hk 8467 add-on reads match the real schema."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.services.candidate_scoring.add_ons import (
    _BUY_ZONE,
    _UPBIT_BOOKS,
    _UPBIT_LOSS_CUTS,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_add_on_reads_run_against_postgres(db_session):
    cutoff = datetime(2000, 1, 1, tzinfo=UTC)
    params = {"symbols": ["KRW-ETH"], "cutoff": cutoff}
    reads = (
        (_BUY_ZONE, {**params, "market": "upbit"}),
        (_UPBIT_BOOKS, {**params, "floor": cutoff - timedelta(seconds=30)}),
        (_UPBIT_LOSS_CUTS, params),
    )
    for statement, bound in reads:
        assert (await db_session.execute(statement, bound)).mappings().all() == []


async def test_upbit_book_selects_latest_eligible_row_per_symbol(db_session):
    # Model commit receipts without requiring a server configured to track them.
    query = (
        _UPBIT_BOOKS.text.replace("public.upbit_exec_", "upbit_exec_")
        .replace("current_setting('track_commit_timestamp') = 'on'", "true")
        .replace("pg_xact_commit_timestamp(r.xmin)", "r.committed_at")
    )
    statement = text(
        """
        WITH upbit_exec_candidate_snapshots(id, observed_at, created_at) AS (
            VALUES (1, 11, 11), (2, 11, 11), (3, 11, 11), (4, 11, 20),
                   (5, 20, 11), (6, 11, 11), (7, 11, 11)
        ),
        upbit_exec_candidate_rows(
            snapshot_id, market, executable, reasons, best_bid, book_received_at,
            committed_at
        ) AS (
            VALUES
                (1, 'KRW-BTC', true, '', 101, 15, 16),
                (2, 'KRW-BTC', true, '', 102, 15, 16),
                (3, 'KRW-BTC', true, '', 103, 19, 20),
                (4, 'KRW-BTC', true, '', 104, 19, 19),
                (5, 'KRW-BTC', true, '', 105, 19, 19),
                (6, 'KRW-BTC', true, '', 106, 20, 19),
                (7, 'KRW-ETH', false, 'spread_wide', 200, 10, 11),
                (7, 'KRW-DOGE', true, '', 300, 9, 11),
                (7, 'KRW-SOL', true, '', 400, 15, 16)
        )
        """
        + query
    )
    rows = await db_session.execute(
        statement,
        {"symbols": ["KRW-BTC", "KRW-DOGE", "KRW-ETH"], "floor": 10, "cutoff": 20},
    )
    assert rows.all() == [
        ("KRW-BTC", True, "", 102, 15),
        ("KRW-ETH", False, "spread_wide", 200, 10),
    ]

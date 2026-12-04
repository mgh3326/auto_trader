"""CI PostgreSQL check that the hk 8467 add-on reads match the real schema."""

from datetime import UTC, datetime, timedelta

import pytest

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

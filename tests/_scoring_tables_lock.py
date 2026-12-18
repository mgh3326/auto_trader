"""Advisory lock for DB tests that create or drop candidate scoring objects.

The migration chain in tests/test_hk7868_holdings_check_fix_db.py and the
files that leave or recreate ``review.candidate_scoring_runs`` share one
namespace.  Hold this lock for the whole test that touches
``review.candidate_scoring_*`` / ``review.reject_candidate_scoring_mutation``
so a concurrent file cannot drop or create the same objects underneath it.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

# Same remedy as toss_ledger_cleanup_lock / journal_tables_lock; distinct id
# so it never collides with another test family's serialisation lock.
SCORING_TABLES_TEST_LOCK_ID = 933_000_933


@contextlib.asynccontextmanager
async def scoring_tables_lock() -> AsyncIterator[None]:
    from sqlalchemy import text

    from app.core.db import engine

    async with engine.connect() as conn:
        await conn.execute(
            text("SELECT pg_advisory_lock(CAST(:lock_id AS bigint))"),
            {"lock_id": SCORING_TABLES_TEST_LOCK_ID},
        )
        try:
            yield
        finally:
            await conn.execute(
                text("SELECT pg_advisory_unlock(CAST(:lock_id AS bigint))"),
                {"lock_id": SCORING_TABLES_TEST_LOCK_ID},
            )

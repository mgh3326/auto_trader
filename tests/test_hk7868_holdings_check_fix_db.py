"""hk 7868 — stale scoring holdings CHECK blocks binance-usdm writes (CI DB).

Production (2026-12-01, after alembic head ``20261201_hk7850_usdm_hold_val``)
holds TWO CHECKs on ``review.candidate_scoring_holdings``: the widened
``ck_candidate_scoring_holdings_broker_market`` (admits ``binance-usdm``) and
the stale hk 7786 one whose on-disk name is the doubled/truncated
``ck_candidate_scoring_holdings_ck_candidate_scoring_hold_95fa``. The stale
CHECK rejects ``binance-usdm x binance`` rows, so
``scripts.account_value_snapshot --account binance-usdm --scoring-market
binance --commit`` fails with IntegrityError.

Root cause pinned here, not just worked around: hk 7786 built the table with
``op.create_table`` passing the full ``ck_...`` name, but production upgrades
run with ``target_metadata=Base.metadata`` in the migration context
(``alembic/env.py``), whose ``ck`` naming convention prefixed the name a
second time. hk 7850's hard-coded ``DROP CONSTRAINT IF EXISTS <bare name>``
matched nothing. This test replays that exact chain — every step under the
same production-like context opts — asserts the broken middle state, then
asserts the hk 7868 revision leaves exactly the widened CHECK and unblocks
the writer.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.base import Base

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "alembic" / "versions"

# The real chain, in dependency order. 7457 only contributes the shared
# append-only trigger function that 7786's triggers call; 7788/7807 touch
# other tables and are irrelevant to this CHECK.
CHAIN = [
    "20261130_hk7457_candidate_scoring",
    "20261201_hk7786_scoring_holdings",
    "20261201_hk7850_usdm_holdings",
    "20261201_hk7850_usdm_hold_val",
]
FIX = "20261201_hk7868_hold_drop"

TABLE = "review.candidate_scoring_holdings"
WIDENED = "ck_candidate_scoring_holdings_broker_market"

INSERT = (
    f"INSERT INTO {TABLE} (broker, account, market, observed_at,"
    " holdings, cash, reasons)"
    " VALUES (:broker, :account, :market, now(),"
    " CAST(:holdings AS JSONB), CAST(:cash AS JSONB), CAST(:reasons AS JSONB))"
)


def _load(name: str):
    path = VERSIONS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(
        name.replace("20261201_", "hk_"), path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade(sync_conn, name: str) -> None:
    module = _load(name)
    # Production-like context: env.py puts Base.metadata (which carries the
    # ck naming convention) in the migration opts, and SchemaObjects copies
    # that convention into op.create_table. A bare MigrationContext without
    # target_metadata would keep the explicit name verbatim and could NOT
    # reproduce the doubled on-disk name.
    context = MigrationContext.configure(
        sync_conn, opts={"target_metadata": Base.metadata}
    )
    with Operations.context(context):
        module.upgrade()


def _downgrade(sync_conn, name: str) -> None:
    module = _load(name)
    context = MigrationContext.configure(
        sync_conn, opts={"target_metadata": Base.metadata}
    )
    with Operations.context(context):
        module.downgrade()


async def _checks(conn) -> list[tuple[str, str]]:
    rows = (
        await conn.execute(
            text(
                "SELECT c.conname, pg_get_constraintdef(c.oid) AS definition"
                " FROM pg_constraint c"
                " JOIN pg_class t ON t.oid = c.conrelid"
                " JOIN pg_namespace n ON n.oid = t.relnamespace"
                " WHERE n.nspname = 'review'"
                " AND t.relname = 'candidate_scoring_holdings'"
                " AND c.contype = 'c'"
                " ORDER BY c.conname"
            )
        )
    ).all()
    return [(r[0], r[1]) for r in rows]


async def _insert(conn, broker: str, market: str):
    await conn.execute(
        text(INSERT),
        {
            "broker": broker,
            "account": "hk7868-test",
            "market": market,
            "holdings": "[]",
            "cash": "{}",
            "reasons": "{}",
        },
    )


async def test_stale_check_blocks_usdm_and_fix_unblocks_it(db_session) -> None:
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
        try:
            for name in CHAIN:
                await conn.run_sync(_upgrade, name)

            # The broken middle state hk 7850 left behind: two CHECKs, the
            # stale one under its doubled/truncated production name.
            checks = await _checks(conn)
            assert len(checks) == 2, checks
            by_name = dict(checks)
            assert WIDENED in by_name
            assert "binance-usdm" in by_name[WIDENED]
            stale = [n for n in by_name if n != WIDENED]
            assert len(stale) == 1
            assert stale[0] != WIDENED
            assert "binance-usdm" not in by_name[stale[0]]

            # Pre-fix writer failure from the brief.
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await _insert(conn, "binance-usdm", "binance")

            await conn.run_sync(_upgrade, FIX)

            # Exactly the widened CHECK remains; the writer unblocks.
            checks = await _checks(conn)
            assert [n for n, _ in checks] == [WIDENED], checks
            await _insert(conn, "binance-usdm", "binance")

            # Pre-existing vocabularies still accepted, others still refused.
            for broker, market in (
                ("kis", "kr"),
                ("toss", "us"),
                ("upbit", "crypto"),
            ):
                await _insert(conn, broker, market)
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await _insert(conn, "kis", "binance")

            # Downgrade is a documented no-op: the widened CHECK stays.
            await conn.run_sync(_downgrade, FIX)
            assert [n for n, _ in await _checks(conn)] == [WIDENED]
        finally:
            await conn.execute(
                text(
                    "DROP TABLE IF EXISTS"
                    " review.candidate_scoring_holdings_publications,"
                    " review.candidate_scoring_holdings,"
                    " review.candidate_scoring_runs"
                )
            )
            await conn.execute(
                text(
                    "DROP FUNCTION IF EXISTS review.reject_candidate_scoring_mutation()"
                )
            )
        await db_session.rollback()

"""hk 8353 — the journal read of ``scripts.kis_live_final_fill`` against the real SQL.

The CLI tests replace the journal read with fakes; this file runs ``read_live_intents``,
``read_evidenced_roots`` and ``load_state`` against the run-owned test database (CI).
``review.kis_live_final_fill_evidence`` is append-only, so every test uses a fresh
order root and the table is never truncated.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.core.db import AsyncSessionLocal, engine
from app.services.execution_intent_gateway.decisions import ChildState
from scripts.kis_live_final_fill import (
    load_state,
    read_evidenced_roots,
    read_live_intents,
)
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.execution_intent_gateway.support import journal_tables_lock

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261204_hk8274_live_final_fill.py"
)


def _upgrade(conn: Any) -> None:
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


async def _ensure_evidence_table() -> None:
    """The test schema is built from the ORM metadata and this table has no model:
    create it from the migration itself, once, so its CHECKs and trigger are real."""
    async with engine.begin() as conn:
        exists = (
            await conn.execute(
                text("SELECT to_regclass('review.kis_live_final_fill_evidence')")
            )
        ).scalar()
        if exists is None:
            await conn.run_sync(_upgrade)


@pytest_asyncio.fixture(autouse=True)
async def _cleanup() -> Any:
    async with journal_tables_lock():
        await _ensure_evidence_table()
        yield
        async with AsyncSessionLocal() as session:
            await session.execute(
                text(
                    "TRUNCATE review.execution_child_requests, review.execution_intents"
                )
            )
            await session.commit()


async def _live_intent_with_submit(account_ref: str = "a" * 64) -> tuple[UUID, str]:
    """One valid v3 ``kis_live`` KRX intent and its committed ``sending`` submit."""
    intent_id, run_id = uuid4(), uuid4()
    root = f"lps:{intent_id}"
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO review.execution_intents "
                "(id, schema_version, strategy, account, venue, symbol, side, "
                "max_quantity, max_notional_krw, limit_price_krw, max_slippage_bps, "
                "position_at_authorization, min_position_after, max_position_after, "
                "plan_version, plan_account_ref, plan_venue, plan_session, "
                "invalidation_price_krw, level_plan_id, level_plan_batch_id, "
                "scoring_run_id, level_plan_side, policy_version, authorization_ref, "
                "expires_at, intent_digest) VALUES "
                "(:id, 3, 'level_plan.v1', 'kis_live', 'krx', '005930', 'buy', "
                "1, 70000, 70000, 0, 0, 0, 1, 1, :account, 'KRX', 'krx_regular', "
                "69000, 1, 1, :run, 'buy', 'p', 'a', now() + interval '1 hour', 'd')"
            ),
            {"id": intent_id, "account": account_ref, "run": run_id},
        )
        await session.execute(
            text(
                "INSERT INTO review.execution_child_requests "
                "(intent_id, idempotency_key, request_digest, action, quantity, "
                "limit_price_krw, state) "
                "VALUES (:id, :key, 'd', 'submit', 1, 70000, 'sending')"
            ),
            {"id": intent_id, "key": root},
        )
        await session.commit()
    return intent_id, root


async def _evidence(root: str, *, final: int = 0) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO review.kis_live_final_fill_evidence "
                "(root_key, order_no, order_day, symbol, side, ordered_qty, "
                "final_filled_qty, ledger_filled_qty, inquiry_rows, observed_at) "
                "VALUES (:root, '0000777', :day, '005930', 'buy', 1, :final, :final, "
                "1, now())"
            ),
            {"root": root, "day": datetime.now(UTC).date(), "final": final},
        )
        await session.commit()


async def test_the_journal_read_returns_a_live_intent_with_its_children() -> None:
    intent_id, root = await _live_intent_with_submit()
    async with AsyncSessionLocal() as session:
        found = await read_live_intents(
            session, since=datetime.now(UTC) - timedelta(days=1)
        )
    mine = [pair for pair in found if pair[0].intent_id == intent_id]
    assert len(mine) == 1
    intent, children = mine[0]
    assert (intent.account, intent.symbol, intent.side) == ("kis_live", "005930", "buy")
    assert intent.plan_account_ref == "a" * 64
    assert [(c.idempotency_key, c.action, c.state) for c in children] == [
        (root, "submit", ChildState.SENDING)
    ]


async def test_the_window_bounds_the_intents_by_their_creation_time() -> None:
    intent_id, _ = await _live_intent_with_submit()
    later = datetime.now(UTC) + timedelta(hours=1)
    async with AsyncSessionLocal() as session:
        inside = await read_live_intents(session, since=later)
        outside = await read_live_intents(session, until=later)
    assert all(pair[0].intent_id != intent_id for pair in inside)
    assert any(pair[0].intent_id == intent_id for pair in outside)


async def test_named_roots_select_their_intents_whatever_the_window() -> None:
    intent_id, root = await _live_intent_with_submit()
    async with AsyncSessionLocal() as session:
        named = await read_live_intents(session, root_keys=[root])
        other = await read_live_intents(session, root_keys=["lps:" + uuid4().hex])
    assert [pair[0].intent_id for pair in named] == [intent_id]
    assert other == []


async def test_the_evidenced_roots_are_the_roots_with_a_recorded_row() -> None:
    _, recorded = await _live_intent_with_submit()
    _, open_root = await _live_intent_with_submit()
    await _evidence(recorded)
    async with AsyncSessionLocal() as session:
        found = await read_evidenced_roots(session, [recorded, open_root])
        none = await read_evidenced_roots(session, [])
    assert found == {recorded} and none == set()


async def test_load_state_lists_an_unsettled_root_outside_the_window() -> None:
    intent_id, root = await _live_intent_with_submit()
    later = datetime.now(UTC) + timedelta(hours=1)
    async with AsyncSessionLocal() as session:
        state = await load_state(session, since=later)
        named = await load_state(session, since=later, root_keys=[root])
    assert (root, str(intent_id)) in list(state.outside_window)
    assert [pair[0].intent_id for pair in state.intents] == []
    # Asked for by name, the root is an intent of the pass and is not "outside".
    assert [pair[0].intent_id for pair in named.intents] == [intent_id]
    assert list(named.outside_window) == []


async def test_load_state_does_not_list_a_settled_root_outside_the_window() -> None:
    _, root = await _live_intent_with_submit()
    await _evidence(root, final=0)  # nothing filled; the ledger books nothing either
    later = datetime.now(UTC) + timedelta(hours=1)
    async with AsyncSessionLocal() as session:
        state = await load_state(session, since=later)
    assert root in state.settled and root in state.evidenced
    assert root not in [r for r, _ in state.outside_window]

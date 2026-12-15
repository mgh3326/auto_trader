"""hk 8027 — level plan funding against the run-owned test database (runs in CI).

What the memory tests cannot prove: the SQL plan source reads the scoring rank and
score the producer stored, the account-wide read finds every kis_mock buy intent,
the account lock really serializes two rounds, and ``review.level_plan_funding_decisions``
accepts the shapes the issuer writes, refuses impossible ones, and cannot be rewritten.

``public.level_plans`` and the decision table are insert-only, so every test uses
fresh symbols and reads its rows back by plan id.
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
from app.services.execution_intent_gateway.level_plan_funding import (
    RESERVATION_LOOKBACK,
    AccountLockBusy,
    CashRead,
    Funding,
)
from app.services.execution_intent_gateway.level_plan_funding_io import (
    SqlAccountLock,
    SqlFundingRecorder,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    issue_level_plan_intents,
    reserved_for_account,
)
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.execution_intent_gateway.support import journal_tables_lock
from tests.services.execution_intent_gateway.test_level_plan_intent_db import (
    ACCOUNT,
    Rig,
    _close,
    _now,
    _symbol,
)

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261202_hk8027_level_plan_funding.py"
)


def _upgrade(conn: Any) -> None:
    """Run the migration's ``upgrade`` on this connection."""
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


async def _ensure_decision_table() -> None:
    """The test schema is built from the ORM metadata, and this table has no ORM
    model (it is migration-owned, like the scoring attempts table): create it from
    the migration itself, once, so the CHECKs and triggers under test are the real ones.
    """
    async with engine.begin() as conn:
        exists = (
            await conn.execute(
                text("SELECT to_regclass('review.level_plan_funding_decisions')")
            )
        ).scalar()
        if exists is None:
            await conn.run_sync(_upgrade)


@pytest_asyncio.fixture(autouse=True)
async def _cleanup() -> Any:
    async with journal_tables_lock():
        await _ensure_decision_table()
        yield
        async with AsyncSessionLocal() as session:
            await session.execute(
                text(
                    "TRUNCATE review.execution_child_requests, review.execution_intents"
                )
            )
            await session.commit()


class _Cash:
    def __init__(self, krw: int) -> None:
        self.krw = krw

    async def read(self) -> CashRead:
        from datetime import UTC, datetime

        return CashRead(orderable_krw=self.krw, read_at=datetime.now(UTC))


async def _publish_ranked(symbol: str, rank: int | None, score: str | None) -> int:
    """A stored plan whose inputs carry the scoring run's rank and score."""
    import app.services.level_plans.store as level_store
    from tests.services.execution_intent_gateway import test_level_plan_intent_db as m

    now = _now()
    batch = m.MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now - timedelta(minutes=5),
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20, "scoring_run_id": str(m.RUN_ID)},
        watchlist_state="absent",
        warnings=(),
        plans=(m._plan(symbol, now),),
        inputs={
            symbol: {
                "bars": {"count": 40},
                **({} if rank is None else {"scoring_rank": rank}),
                **({} if score is None else {"scoring_score": score}),
            }
        },
    )
    async with AsyncSessionLocal() as session:
        await m._store_run(session)  # hk 9129
        await level_store.insert_batch(session, batch)
        await session.commit()
        return int(
            (
                await session.execute(
                    text(
                        "SELECT id FROM public.level_plans WHERE symbol = :symbol "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"symbol": symbol},
                )
            ).scalar_one()
        )


async def _decisions(*plan_ids: int) -> list[Any]:
    async with AsyncSessionLocal() as session:
        return list(
            (
                await session.execute(
                    text(
                        "SELECT plan_id, outcome, reason, intent_id, cash_krw, "
                        "reserved_krw, available_krw, scoring_rank, requested_krw "
                        "FROM review.level_plan_funding_decisions "
                        "WHERE plan_id = ANY(:ids) ORDER BY id"
                    ),
                    {"ids": list(plan_ids)},
                )
            ).mappings()
        )


def _funding(rig: Rig, krw: int) -> Funding:
    return Funding(
        cash=_Cash(krw),
        lock=SqlAccountLock(),
        recorder=SqlFundingRecorder(AsyncSessionLocal),
    )


async def _round(rig: Rig, krw: int, *plan_ids: int) -> Any:
    return await issue_level_plan_intents(
        rig.source,
        rig.evidence,
        rig.store,
        requests=[
            IssueRequest(plan_id=p, position=0, account_ref=ACCOUNT) for p in plan_ids
        ],
        now=_now(),
        funding=_funding(rig, krw),
        session_close=_close,
    )


async def test_the_source_reads_the_scoring_rank_and_score_the_producer_stored() -> (
    None
):
    rig = Rig()
    ranked = await _publish_ranked(_symbol(), 4, "0.6125")
    unranked = await _publish_ranked(_symbol(), None, None)
    row = await rig.source.plan(ranked)
    assert row is not None
    assert (row.scoring_rank, row.scoring_score) == (4, "0.6125")
    plain = await rig.source.plan(unranked)
    assert plain is not None
    assert (plain.scoring_rank, plain.scoring_score) == (None, None)


async def test_two_plans_triggering_together_are_funded_in_rank_order_and_recorded() -> (
    None
):
    rig = Rig()
    low = await _publish_ranked(_symbol(), 2, "0.40")
    high = await _publish_ranked(_symbol(), 1, "0.90")
    # Cash for one of the two 1,500,000 plans.
    first, second = await _round(rig, 2_000_000, low, high)

    assert first.refusal is not None and first.refusal.code == "not_funded"
    assert second.result is not None and second.result.created is True

    rows = await _decisions(low, high)
    assert [(r["plan_id"], r["outcome"], r["reason"]) for r in rows] == [
        (high, "funded", "reserved"),
        (low, "not_funded", "insufficient_cash"),
    ]
    assert rows[0]["intent_id"] == second.result.intent_id
    assert rows[1]["intent_id"] is None
    assert (rows[1]["reserved_krw"], rows[1]["available_krw"]) == (0, 500_000)
    assert rows[1]["scoring_rank"] == 2 and rows[1]["requested_krw"] == 1_500_000


async def test_an_earlier_intent_holds_cash_read_from_the_database() -> None:
    rig = Rig()
    a = await _publish_ranked(_symbol(), 1, "0.9")
    b = await _publish_ranked(_symbol(), 1, "0.8")
    await _round(rig, 2_000_000, a)
    book = await reserved_for_account(rig.source, rig.evidence, now=_now())
    assert book.total_krw == 1_500_000
    (blocked,) = await _round(rig, 2_000_000, b)
    assert blocked.refusal is not None and blocked.refusal.code == "not_funded"
    rows = await _decisions(b)
    assert (rows[0]["reserved_krw"], rows[0]["available_krw"]) == (
        1_500_000,
        500_000,
    )

    since_the_future = _now() + RESERVATION_LOOKBACK + timedelta(days=30)
    assert await rig.source.account_buy_intents(since=since_the_future) == []


async def test_a_duplicate_trigger_is_one_intent_and_one_decision_row() -> None:
    rig = Rig()
    plan_id = await _publish_ranked(_symbol(), 1, "0.9")
    first, duplicate = await _round(rig, 5_000_000, plan_id, plan_id)
    (again,) = await _round(rig, 5_000_000, plan_id)
    assert first.result is not None and first.result.created
    assert duplicate.result is not None and not duplicate.result.created
    assert again.result is not None and not again.result.created
    assert len(await _decisions(plan_id)) == 1


async def test_the_account_lock_serializes_two_rounds_without_holding_a_connection() -> (
    None
):
    account = f"acct_{uuid4().hex}"
    holder_lock = SqlAccountLock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with holder_lock.hold(account):
            entered.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await entered.wait()

    # A second round cannot get the lock inside its wait: it gives up as busy.
    impatient = SqlAccountLock(timeout=0.3, first_backoff=0.05)
    with pytest.raises(AccountLockBusy):
        async with impatient.hold(account):
            raise AssertionError("the body must not start while the lock is held")
    # Another account is free meanwhile.
    async with impatient.hold(f"acct_{uuid4().hex}"):
        pass

    # A patient waiter gets it as soon as the holder is done.
    patient = SqlAccountLock(timeout=10, first_backoff=0.05)

    async def waiter() -> bool:
        async with patient.hold(account):
            return True

    second = asyncio.create_task(waiter())
    await asyncio.sleep(0.2)
    assert not second.done()
    release.set()
    assert await asyncio.wait_for(second, timeout=10) is True
    await task


async def _backend_state(account: str) -> list[tuple[int, str | None]]:
    """(pid, state) of every backend holding the account's advisory lock."""
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        account_lock_key,
    )

    key = account_lock_key(account)
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT l.pid, a.state FROM pg_locks l "
                "LEFT JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' AND l.objsubid = 1 AND l.granted "
                "AND l.classid = :classid AND l.objid = :objid"
            ),
            {"classid": (key >> 32) & 0xFFFFFFFF, "objid": key & 0xFFFFFFFF},
        )
        found = [(int(pid), state) for pid, state in rows.all()]
        await conn.commit()
        return found


async def test_the_lock_holder_is_not_idle_in_a_transaction_and_a_killed_backend_is_lost() -> (
    None
):
    from app.services.execution_intent_gateway.level_plan_funding import (
        AccountLockLost,
    )

    account = f"acct_{uuid4().hex}"
    async with SqlAccountLock().hold(account) as lease:
        await lease.check()
        ((pid, state),) = await _backend_state(account)
        # The lock must not pin the backend in a transaction, or a server idle
        # timeout would release it silently (hk 8061).
        assert state != "idle in transaction"

        # The server kills the holder: the round must find out before it writes.
        async with engine.connect() as admin:
            await admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await asyncio.sleep(0.2)
        assert await _backend_state(account) == []
        with pytest.raises(AccountLockLost):
            await lease.check()


async def test_the_table_refuses_an_impossible_row_and_any_rewrite() -> None:
    plan_id = await _publish_ranked(_symbol(), 1, "0.9")
    columns = (
        "round_id, account_ref, plan_id, plan_version, symbol, requested_krw, "
        "outcome, reason, cash_krw, cash_read_at, reserved_krw, available_krw, "
        "intent_id, decided_at"
    )
    values = (
        ":round, :acct, :plan, 1, '123456', 1000, :outcome, :reason, :cash, "
        ":read_at, :reserved, :available, :intent, now()"
    )
    base = {
        "round": uuid4(),
        "acct": ACCOUNT,
        "plan": plan_id,
        "outcome": "funded",
        "reason": "reserved",
        "cash": 5000,
        "read_at": _now(),
        "reserved": 0,
        "available": 5000,
        "intent": uuid4(),
    }
    insert = text(
        f"INSERT INTO review.level_plan_funding_decisions ({columns}) VALUES ({values})"
    )
    async with AsyncSessionLocal() as session:
        await session.execute(insert, base)  # the shape the issuer writes
        await session.commit()
    for bad in (
        {**base, "intent": None},  # funded without an intent
        {**base, "outcome": "cash_unknown", "reason": "cash_stale"},  # with numbers
        {**base, "outcome": "not_funded", "reason": "cash_stale", "intent": None},
    ):
        async with AsyncSessionLocal() as session:
            with pytest.raises(DBAPIError):
                await session.execute(insert, bad)
            await session.rollback()
    for statement in (
        "UPDATE review.level_plan_funding_decisions SET reason = reason",
        "DELETE FROM review.level_plan_funding_decisions",
        "TRUNCATE review.level_plan_funding_decisions",
    ):
        async with AsyncSessionLocal() as session:
            with pytest.raises(DBAPIError):
                await session.execute(text(statement))
            await session.rollback()

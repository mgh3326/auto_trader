"""hk 6991 — the v3 binding against the run-owned test database (runs in CI).

Proves what the memory test cannot: the SQL plan guard reads the daily_plan
tables under the row lock, the v3 CHECKs hold, and the journal trigger accepts
``not_sent`` for a v3 intent only with a v3 reason.
"""

from __future__ import annotations

import asyncio
import json
import random
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
from app.schemas.execution_intent import ExecutionIntentV1, SubmitChild
from app.services.execution_intent_gateway.decisions import ChildState, Decision
from app.services.execution_intent_gateway.gateway import IntentGateway
from app.services.execution_intent_gateway.plan_binding import SqlPlanGuard
from app.services.execution_intent_gateway.plan_issuer import (
    IssueRequest,
    build_intent,
)
from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.execution_intent_gateway.support import (
    ENABLED,
    FakeBroker,
    FakeKillSwitch,
    journal_tables_lock,
)
from tests.services.execution_intent_gateway.test_plan_version import KEY, SYMBOL, _row

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture(autouse=True)
async def _cleanup() -> Any:
    async with journal_tables_lock():
        yield
        async with AsyncSessionLocal() as session:
            await session.execute(
                text(
                    "TRUNCATE review.execution_child_requests, review.execution_intents"
                )
            )
            await session.commit()


def _now() -> datetime:
    return datetime.now(UTC)


async def _publish(head_id: Any, seq: int, body: dict, kind: str = "event") -> None:
    async with AsyncSessionLocal() as session:
        version_id = uuid4()
        await session.execute(
            text(
                "INSERT INTO review.daily_plan_versions (id, head_id, seq, kind, "
                "idempotency_key, request_sha256, strategy_id, strategy_rule_version, "
                "policy_version, policy_content_hash, metadata) VALUES (:id, :head, "
                ":seq, :kind, :key, 'h', 'plan-entry-test', 'v', 'policy-v1', 'c', "
                "'{}')"
            ),
            {
                "id": version_id,
                "head": head_id,
                "seq": seq,
                "kind": kind,
                "key": f"k{seq}-{uuid4()}",
            },
        )
        await session.execute(
            text(
                "INSERT INTO review.daily_plan_rows (id, version_id, row_kind, market, "
                "symbol, action, action_basis, execution_state, body) VALUES (:id, "
                ":version, 'candidate', 'kr', :symbol, 'new', 'scored', 'executable', "
                "CAST(:body AS jsonb))"
            ),
            {
                "id": uuid4(),
                "version": version_id,
                "symbol": SYMBOL,
                "body": json.dumps(body),
            },
        )
        await session.commit()


async def _head() -> Any:
    head_id = uuid4()
    day = date(2032, 1, 1) + timedelta(days=random.randrange(3000))
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO review.daily_plan_heads (id, market, session_date, mode, "
                "cutoff_at) VALUES (:id, 'kr', :day, 'executable', now())"
            ),
            {"id": head_id, "day": day},
        )
        await session.commit()
    return head_id


def _v3(head_id: Any, seq: int) -> Any:
    body = _row(valid_until=(_now() + timedelta(hours=2)).isoformat())
    return build_intent(
        version={
            "head_id": head_id,
            "seq": seq,
            "strategy_id": "plan-entry-test",
            "policy_version": "policy-v1",
        },
        row={"body": body, "action": "new", "symbol": SYMBOL},
        request=IssueRequest(
            market="kr", day=_now().date(), seq=seq, row_key=KEY, position=0
        ),
        now=_now(),
    )


async def test_the_sql_guard_refuses_a_stale_row_and_allows_a_current_one() -> None:
    head_id = await _head()
    await _publish(head_id, 1, _row(), kind="premarket")
    guard = SqlPlanGuard(AsyncSessionLocal)
    store = SqlAlchemyGatewayStore(AsyncSessionLocal, plan_guard=guard)
    broker = FakeBroker()
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_mock": broker},
        kill_switch=FakeKillSwitch(),
        environment=ENABLED,
        plan_guard=guard,
    )
    intent = _v3(head_id, 1)
    await store.store_intent(intent, now=_now())

    def submit(key: str) -> SubmitChild:
        return SubmitChild(
            action="submit",
            intent_id=intent.intent_id,
            idempotency_key=key,
            quantity=1,
            limit_price_krw=70_000,
        )

    await _publish(head_id, 2, _row(), kind="fill")  # observation only
    first = await gateway.handle(submit("v3-db-child-0001"), confirm=True)
    assert first.status == "accepted" and len(broker.calls) == 1

    await _publish(head_id, 3, _row(would_be_quantity="8"))
    stale = await gateway.handle(submit("v3-db-child-0002"), confirm=True)
    assert (stale.status, stale.reason) == ("refused", "plan_version_stale")
    assert len(broker.calls) == 1


async def _child(intent_id: Any, key: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO review.execution_child_requests (intent_id, "
                "idempotency_key, request_digest, action, quantity, limit_price_krw, "
                "state) VALUES (:intent, :key, 'd', 'submit', 1, 70000, 'sending')"
            ),
            {"intent": intent_id, "key": key},
        )
        await session.commit()


async def _not_sent(key: str, reason: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "UPDATE review.execution_child_requests SET state = 'not_sent', "
                "refusal_reason = :reason, finished_at = now() "
                "WHERE idempotency_key = :key"
            ),
            {"key": key, "reason": reason},
        )
        await session.commit()


async def test_the_trigger_takes_not_sent_on_v3_only_with_a_v3_reason() -> None:
    head_id = await _head()
    store = SqlAlchemyGatewayStore(AsyncSessionLocal)
    v3 = _v3(head_id, 1)
    await store.store_intent(v3, now=_now())
    await _child(v3.intent_id, "v3-trigger-0001")
    await _not_sent("v3-trigger-0001", "plan_version_stale")

    await _child(v3.intent_id, "v3-trigger-0002")
    with pytest.raises(DBAPIError, match="not_sent needs a proven reason"):
        await _not_sent("v3-trigger-0002", "submissions_killed")

    v1 = ExecutionIntentV1.model_validate(
        {
            **v3.model_dump(mode="json", exclude={"plan"}),
            "schema_version": 1,
            "intent_id": str(uuid4()),
        }
    )
    await store.store_intent(v1, now=_now())
    await _child(v1.intent_id, "v1-trigger-0001")
    with pytest.raises(DBAPIError, match="not_sent needs a proven reason"):
        await _not_sent("v1-trigger-0001", "plan_version_stale")


async def test_a_v3_row_needs_every_plan_column() -> None:
    async with AsyncSessionLocal() as session:
        with pytest.raises(DBAPIError, match="ck_execution_intents_v3_shape"):
            await session.execute(
                text(
                    "INSERT INTO review.execution_intents (id, schema_version, strategy, "
                    "account, venue, symbol, side, max_quantity, max_notional_krw, "
                    "limit_price_krw, max_slippage_bps, position_at_authorization, "
                    "min_position_after, max_position_after, policy_version, "
                    "authorization_ref, expires_at, intent_digest) VALUES (:id, 3, 's', "
                    "'kis_mock', 'krx', '005930', 'buy', 1, 70000, 70000, 0, 0, 0, 1, "
                    "'p', 'a', now() + interval '1 hour', 'd')"
                ),
                {"id": uuid4()},
            )
        await session.rollback()


async def test_strategy_send_lock_probe_requires_a_held_postgres_lock() -> None:
    """The real pg_locks projection identifies the exact signed-bigint key."""
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    strategy = f"test-strategy-{uuid4().hex}"
    async with AsyncSessionLocal() as session:
        acquired = (
            await session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended(:key, 7454)), "
                    "pg_backend_pid()"
                ),
                {"key": f"strategy:{strategy}"},
            )
        ).first()
        reader = SqlStrategyReader(session, prove_send_lock=True)
        reader._lock_pid = acquired[1]
        assert await reader.send_lock_still_owned(strategy)
        await session.rollback()
        assert not await reader.send_lock_still_owned(strategy)
        await session.rollback()


async def test_live_authority_timeouts_are_transaction_local_and_never_relaxed() -> (
    None
):
    from app.services.execution_intent_gateway.kis_live_forwarder import (
        _arm_transaction_timeouts,
    )

    query = text(
        "SELECT CAST(s.setting AS bigint), CAST(i.setting AS bigint) "
        "FROM pg_settings AS s CROSS JOIN pg_settings AS i "
        "WHERE s.name = 'statement_timeout' "
        "AND i.name = 'idle_in_transaction_session_timeout'"
    )
    async with AsyncSessionLocal() as session:
        original = (await session.execute(query)).first()
        await session.execute(text("SET LOCAL statement_timeout = '4000ms'"))
        await session.execute(
            text("SET LOCAL idle_in_transaction_session_timeout = '20000ms'")
        )
        assert await _arm_transaction_timeouts(session)
        assert tuple((await session.execute(query)).first()) == (4000, 20000)
        await session.rollback()
        assert tuple((await session.execute(query)).first()) == tuple(original)
        await session.rollback()


async def _live_sending_child() -> tuple[SqlAlchemyGatewayStore, Any, Any, SubmitChild]:
    """One valid v3 live intent and its already-committed sending child."""
    from tests.services.execution_intent_gateway.test_live_kis_migration import (
        MIGRATION,
    )

    intent_id, run_id = uuid4(), uuid4()
    key = f"live-guard-{uuid4().hex[:16]}"
    async with AsyncSessionLocal() as session:
        await session.execute(text(MIGRATION.GUARD_DDL[0]))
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
            {"id": intent_id, "account": "a" * 64, "run": run_id},
        )
        await session.execute(
            text(
                "INSERT INTO review.execution_child_requests "
                "(intent_id, idempotency_key, request_digest, action, quantity, "
                "limit_price_krw, state) VALUES (:id, :key, 'd', 'submit', 1, 70000, 'sending')"
            ),
            {"id": intent_id, "key": key},
        )
        await session.commit()
    store = SqlAlchemyGatewayStore(AsyncSessionLocal)
    journal = await store.read_intent_journal(intent_id)
    assert journal is not None and len(journal.children) == 1
    request = SubmitChild(
        action="submit",
        intent_id=intent_id,
        idempotency_key=key,
        quantity=1,
        limit_price_krw=70000,
    )
    return store, journal.intent, journal.children[0], request


async def test_live_guard_lock_timeout_records_not_sent_and_unblocks_next_intent() -> (
    None
):
    from app.services.daily_plan.row_lock import lock_plan_row
    from app.services.execution_intent_gateway.plan_binding import (
        KisMockLedgerSettlement,
        SqlPlanFacts,
    )

    store, intent, child, request = await _live_sending_child()

    @asynccontextmanager
    async def timed_session() -> Any:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SET LOCAL statement_timeout = '100ms'"))
            yield session

    guard = SqlPlanGuard(timed_session)
    broker = FakeBroker()
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_live": broker},
        kill_switch=FakeKillSwitch(),
        environment=ENABLED,
        plan_guard=guard,
    )
    async with AsyncSessionLocal() as blocker:
        await lock_plan_row(
            blocker, intent.plan_account_ref, intent.symbol, intent.plan_venue
        )
        result = await asyncio.wait_for(
            gateway._forward_plan_bound(request, intent, child, Decision()), timeout=5
        )
        assert (result.status, result.reason) == ("refused", "strategy_unavailable")
        assert broker.calls == []
        await blocker.rollback()
    stored = await store.read_child(request.idempotency_key)
    assert stored is not None and stored[1].state is ChildState.NOT_SENT
    async with AsyncSessionLocal() as reader:
        facts = SqlPlanFacts(KisMockLedgerSettlement())
        assert not await facts.prior_unsettled(
            reader, replace(intent, intent_id=uuid4())
        )
        await reader.rollback()


async def test_live_child_compare_and_set_allows_one_terminal_outcome() -> None:
    store, _intent, child, _request = await _live_sending_child()
    accepted, uncertain = await asyncio.gather(
        store.finish(
            child.child_id,
            state=ChildState.ACCEPTED,
            broker_order_id="123",
            result={},
            now=_now(),
        ),
        store.finish(
            child.child_id,
            state=ChildState.UNCERTAIN,
            broker_order_id=None,
            result={},
            now=_now(),
        ),
    )
    assert (accepted, uncertain) in {(True, False), (False, True)}


async def test_live_send_locks_exclude_account_updates_and_level_plan_publisher() -> (
    None
):
    """The real PostgreSQL locks fence both existing writers until rollback."""
    from app.services.execution_intent_gateway.account_control import (
        PostgresAccountControlStore,
    )
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    strategy = f"test-strategy-{uuid4().hex}"
    symbol = f"lock-test-{uuid4().hex}"
    async with AsyncSessionLocal() as send, AsyncSessionLocal() as writer:
        acquired = (
            await send.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended(:key, 7454)), "
                    "pg_backend_pid()"
                ),
                {"key": f"strategy:{strategy}"},
            )
        ).first()
        await send.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:kr:{symbol}"},
        )
        await PostgresAccountControlStore(
            "kis_live_kr", AsyncSessionLocal
        ).read_for_send(send, account="kis_live_kr")
        reader = SqlStrategyReader(send, prove_send_lock=True)
        reader._lock_pid = acquired[1]
        assert await reader.send_lock_still_owned(strategy, plan_symbol=symbol)

        await writer.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError) as account_timeout:
            await writer.execute(
                text(
                    "UPDATE review.execution_account_control SET mode = mode, "
                    "updated_by = 'operator:test' "
                    "WHERE account = 'kis_live_kr'"
                )
            )
        assert account_timeout.value.orig.sqlstate == "55P03"
        await writer.rollback()

        await writer.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError) as plan_timeout:
            await writer.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
                {"key": f"level-plan:kr:{symbol}"},
            )
        assert plan_timeout.value.orig.sqlstate == "55P03"
        await writer.rollback()

        await send.rollback()
        assert not await reader.send_lock_still_owned(strategy, plan_symbol=symbol)
        await send.rollback()
        await writer.execute(
            text(
                "UPDATE review.execution_account_control SET mode = mode, "
                "updated_by = 'operator:test' "
                "WHERE account = 'kis_live_kr'"
            )
        )
        await writer.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:kr:{symbol}"},
        )
        await writer.rollback()

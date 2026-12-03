"""Approved-strategy identity and stage checks."""

import pytest

from app.services.execution_intent_gateway import plan_binding
from app.services.execution_intent_gateway.decisions import Refusal
from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    StrategyStage,
    check_live_strategy,
)
from tests.services.execution_intent_gateway.support import intent_snapshot


class Registry:
    def __init__(self, row):
        self.row = row
        self.reads = 0

    async def current(self, strategy):
        self.reads += 1
        return self.row


@pytest.mark.asyncio
async def test_each_boundary_rereads_and_a_pause_refuses():
    registry = Registry(StrategyStage("level_plan.v1", "live", ["kr"]))
    for _ in range(2):
        assert await check_live_strategy(
            registry, strategy="level_plan.v1", market="kr"
        )
    registry.row = StrategyStage("level_plan.v1", "paused", ["kr"])
    assert not await check_live_strategy(
        registry, strategy="level_plan.v1", market="kr"
    )
    assert registry.reads == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        None,
        StrategyStage("level_plan.v2", "live", ["kr"]),
        StrategyStage("level_plan.v1", "live_candidate", ["kr"]),
        StrategyStage("level_plan.v1", "live", ["us_day"]),
    ],
)
async def test_missing_wrong_strategy_stage_or_market_refuses(row):
    assert not await check_live_strategy(
        Registry(row), strategy="level_plan.v1", market="kr"
    )


@pytest.mark.asyncio
async def test_unknown_market_refuses_without_reading():
    registry = Registry(StrategyStage("level_plan.v1", "live", ["kr"]))
    assert not await check_live_strategy(
        registry, strategy="level_plan.v1", market="unknown"
    )
    assert registry.reads == 0


class FakeResult:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row


class FakeSession:
    def __init__(self, isolation, row):
        self.isolation = isolation
        self.row = row
        self.statements = []

    async def scalar(self, statement):
        return self.isolation

    async def execute(self, statement, params):
        self.statements.append((str(statement), params))
        return FakeResult(self.row)


@pytest.mark.asyncio
async def test_sql_reader_serializes_with_the_strategy_writer():
    session = FakeSession("read committed", ("level_plan.v1", "live", ["kr"]))
    assert await check_live_strategy(
        SqlStrategyReader(session), strategy="level_plan.v1", market="kr"
    )
    lock, lookup = session.statements
    assert "pg_advisory_xact_lock" in lock[0]
    assert lock[1] == {"key": "strategy:level_plan.v1"}
    assert lookup[1] == {"strategy": "level_plan.v1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "new_pid,held,expected",
    [(101, True, True), (102, True, False), (101, False, False)],
)
async def test_sql_send_lock_proof_requires_original_backend_and_exact_lock(
    new_pid, held, expected
):
    class ProofSession(FakeSession):
        async def execute(self, statement, params):
            sql = str(statement)
            self.statements.append((sql, params))
            if "pg_locks" in sql:
                return FakeResult((new_pid, held))
            if "pg_advisory_xact_lock" in sql:
                return FakeResult((None, 101))
            return FakeResult(self.row)

    fake_db = ProofSession("read committed", ("level_plan.v1", "live", ["kr"]))
    reader = SqlStrategyReader(fake_db, prove_send_lock=True)
    assert await check_live_strategy(reader, strategy="level_plan.v1", market="kr")
    assert await reader.send_lock_still_owned("level_plan.v1") is expected
    statement, params = fake_db.statements[-1]
    assert (
        "l.objsubid = 1" in statement
        and "l.classid" in statement
        and "l.objid" in statement
    )
    assert params == {"key": "strategy:level_plan.v1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "new_pid,strategy_held,plan_held,expected",
    [
        (101, True, True, True),
        (102, True, True, False),
        (101, False, True, False),
        (101, True, False, False),
    ],
)
async def test_live_send_proof_requires_both_exact_locks_on_original_backend(
    new_pid, strategy_held, plan_held, expected
):
    class ProofSession(FakeSession):
        async def execute(self, statement, params):
            sql = str(statement)
            self.statements.append((sql, params))
            if "pg_locks" in sql:
                return FakeResult((new_pid, strategy_held, plan_held))
            if "pg_advisory_xact_lock" in sql:
                return FakeResult((None, 101))
            return FakeResult(self.row)

    fake_db = ProofSession("read committed", ("level_plan.v1", "live", ["kr"]))
    reader = SqlStrategyReader(fake_db, prove_send_lock=True)
    assert await check_live_strategy(reader, strategy="level_plan.v1", market="kr")
    assert (
        await reader.send_lock_still_owned("level_plan.v1", plan_symbol="005930")
        is expected
    )
    statement, params = fake_db.statements[-1]
    assert "hashtextextended(:plan_key, 7464)" in statement
    assert params == {
        "key": "strategy:level_plan.v1",
        "plan_key": "level-plan:kr:005930",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected",
    [
        ("ACTIVE", "ACTIVE"),
        ("GLOBAL_FREEZE", "GLOBAL_FREEZE"),
        ("DAILY_LOSS_FREEZE", "GLOBAL_FREEZE"),
    ],
)
async def test_send_control_reads_the_exact_account_with_postgres_share_lock(
    mode, expected
):
    from sqlalchemy.dialects import postgresql

    from app.services.execution_intent_gateway.account_control import (
        PostgresAccountControlStore,
    )

    class AccountSession:
        async def execute(self, statement):
            self.query = statement.compile(dialect=postgresql.dialect())
            return FakeResult((mode, "test", "operator", None))

    session = AccountSession()
    store = PostgresAccountControlStore("kis_live_kr", lambda: None)
    state = await store.read_for_send(session, account="kis_live_kr")
    assert state.mode.value == expected
    assert "FOR SHARE" in str(session.query)
    assert "kis_live_kr" in session.query.params.values()


@pytest.mark.asyncio
async def test_sql_reader_refuses_an_isolation_level_that_can_hide_a_pause():
    session = FakeSession("repeatable read", ("level_plan.v1", "live", ["kr"]))
    assert not await check_live_strategy(
        SqlStrategyReader(session), strategy="level_plan.v1", market="kr"
    )
    assert session.statements == []


class PlanFacts:
    async def latest_change_seq(self, session, intent):
        return intent.plan_version

    async def prior_unsettled(self, session, intent):
        return False


@pytest.mark.asyncio
async def test_live_stage_is_rechecked_at_child_reservation(monkeypatch):
    async def take_plan_lock(*args):
        return None

    monkeypatch.setattr(plan_binding, "lock_plan_row", take_plan_lock)
    guard = plan_binding.SqlPlanGuard(lambda: None, facts=PlanFacts())
    intent = intent_snapshot(
        account="kis_live",
        schema_version=3,
        strategy="level_plan.v1",
        plan_version=1,
        plan_account_ref="acct_" + "a" * 32,
        plan_venue="KRX",
        level_plan_id=1,
    )
    active = FakeSession("read committed", (intent.strategy, "live", ["kr"]))
    paused = FakeSession("read committed", (intent.strategy, "paused", ["kr"]))
    assert await guard.at_reservation(active, intent, "submit") is None
    assert (
        await guard.at_reservation(paused, intent, "submit")
        == Refusal.STRATEGY_NOT_LIVE
    )
    # A paused strategy must still be able to cancel an existing order.
    assert await guard.at_reservation(paused, intent, "cancel") is None

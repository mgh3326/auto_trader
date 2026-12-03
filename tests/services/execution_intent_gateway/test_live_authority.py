"""Approved-strategy identity and stage checks."""

import pytest

from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    StrategyStage,
    check_live_strategy,
)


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
async def test_sql_reader_refuses_an_isolation_level_that_can_hide_a_pause():
    session = FakeSession("repeatable read", ("level_plan.v1", "live", ["kr"]))
    assert not await check_live_strategy(
        SqlStrategyReader(session), strategy="level_plan.v1", market="kr"
    )
    assert session.statements == []

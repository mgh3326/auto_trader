from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.routers.strategy_registry import get_runner_config
from app.services.strategy_registry import (
    StrategyEvent,
    WatchEntry,
    append_strategy_event,
    change_watchlist,
    watchlist_rows,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def registry_db(db_session):
    def upgrade(connection):
        for name in (
            "20261130_hk7454_registry.py",
            "20261205_hk8499_watchlist_no_cap.py",
        ):
            path = Path(__file__).resolve().parents[2] / "alembic/versions" / name
            spec = spec_from_file_location(path.stem, path)
            assert spec and spec.loader
            migration = module_from_spec(spec)
            spec.loader.exec_module(migration)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

    for role in ("at_app", "at_desk_login"):
        await db_session.execute(
            text(f"""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
                    CREATE ROLE {role} NOINHERIT;
                END IF;
            END $$
        """)
        )
    connection = await db_session.connection()
    await connection.run_sync(upgrade)
    try:
        yield db_session
    finally:
        await db_session.rollback()


async def test_watchlist_revisions_budget_and_exact_wire_values(registry_db):
    db_session = registry_db
    actor = "operator:tests"
    first = "REG" + uuid4().hex[:12].upper()
    second = "REG" + uuid4().hex[:12].upper()
    entry = WatchEntry.model_validate(
        {"budget_krw": "3000000", "max_buy_price": "1.00000000000000001"}
    )

    await db_session.execute(text("SET LOCAL ROLE at_desk_login"))
    await change_watchlist(
        db_session, "us_day", first, entry, actor=actor, reason="preview", commit=False
    )
    assert await watchlist_rows(db_session, "us_day", symbol=first) == []
    await change_watchlist(
        db_session, "us_day", first, entry, actor=actor, reason="add", commit=True
    )
    # Summed active budgets exceed 3,000,000 KRW: there is no market total cap (hk 8499).
    await change_watchlist(
        db_session,
        "us_day",
        second,
        WatchEntry(),
        actor=actor,
        reason="sum above former cap",
        commit=True,
    )

    config = await get_runner_config("us_day", db_session)
    row = next(row for row in config["watchlist"] if row["symbol"] == first)
    assert row["max_buy_price"] == "1.00000000000000001"
    active = sum(Decimal(item["budget_krw"]) for item in config["watchlist"])
    assert Decimal(config["market_budget_krw"]) == active == Decimal("4500000")

    await change_watchlist(
        db_session, "us_day", first, None, actor=actor, reason="remove", commit=True
    )
    assert await watchlist_rows(db_session, "us_day", symbol=first) == []
    history = await watchlist_rows(db_session, "us_day", symbol=first, history=True)
    assert [(row["removed"], row["reason"]) for row in history] == [
        (True, "remove"),
        (False, "add"),
    ]

    await db_session.execute(text("RESET ROLE"))
    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(
                text(
                    "UPDATE public.operator_watchlist_history SET reason = 'changed' WHERE version = :v"
                ),
                {"v": history[0]["version"]},
            )


async def test_registry_shows_latest_mock_and_live_for_requested_market(registry_db):
    db_session = registry_db
    event = {
        "strategy_id": uuid4().hex,
        "code_sha": "a" * 40,
        "markets": ["binance", "upbit"],
        "price_inputs": ["candles"],
        "non_price_inputs": ["funding"],
        "evidence_refs": ["decision/test-live"],
        "metrics": {"mock_round_trip_succeeded": True, "expectancy_after_cost": "0.1"},
    }

    async def append(stage, *, operator_write=False, **updates):
        return await append_strategy_event(
            db_session,
            StrategyEvent.model_validate({**event, "stage": stage, **updates}),
            operator_write=operator_write,
        )

    async def stages(market):
        config = await get_runner_config(market, db_session)
        return [
            row["stage"]
            for row in config["strategies"]
            if row["strategy_id"] == event["strategy_id"]
        ]

    await db_session.execute(text("SET LOCAL ROLE at_app"))
    await append("mock_running")
    assert await stages("upbit") == ["mock_running"]
    assert await stages("kr") == []
    await append("live_candidate")
    assert await stages("binance") == []
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db_session.begin_nested():
            await db_session.execute(
                text("""
                INSERT INTO public.strategy_stage_events
                    (strategy_id, code_sha, markets, price_inputs, non_price_inputs,
                     stage, evidence_refs, metrics)
                VALUES ('unauthorized-live', repeat('a', 40), ARRAY['kr'],
                        ARRAY[]::text[], ARRAY[]::text[], 'live', ARRAY['test/ref'], '{}')
            """)
            )
    with pytest.raises(DBAPIError, match="requires an operator writer"):
        async with db_session.begin_nested():
            await append("live", live_decision_ref="decision/test-live")

    with pytest.raises(DBAPIError, match="qualifying evidence"):
        async with db_session.begin_nested():
            unqualified = StrategyEvent.model_validate(
                {
                    **event,
                    "stage": "live_candidate",
                    "metrics": {},
                }
            )
            await db_session.execute(
                text(
                    "SELECT public.append_non_live_strategy_event(CAST(:event AS jsonb))"
                ),
                {"event": unqualified.model_dump_json()},
            )

    await db_session.execute(text("SET LOCAL ROLE at_desk_login"))
    with pytest.raises(DBAPIError, match="matching candidacy"):
        async with db_session.begin_nested():
            await append(
                "live",
                operator_write=True,
                code_sha="b" * 40,
                live_decision_ref="decision/test-live",
            )
    await append("live", operator_write=True, live_decision_ref="decision/test-live")
    assert await stages("binance") == ["live"]
    version = await append("retired", operator_write=True)
    await db_session.execute(text("RESET ROLE"))
    assert await stages("upbit") == []
    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM public.strategy_stage_events WHERE version = :v"),
                {"v": version},
            )


@pytest.mark.parametrize("budget", ["NaN", "Infinity"])
async def test_watchlist_budget_check_refuses_non_finite_values(registry_db, budget):
    """hk 8499: dropping the 3,000,000 cap must not admit NaN or Infinity."""
    with pytest.raises(DBAPIError, match="operator_watchlist_history_budget_krw_check"):
        await registry_db.execute(
            text(
                "INSERT INTO public.operator_watchlist_history "
                "(market, symbol, budget_krw, allowed_side, actor, reason) "
                "VALUES ('upbit', 'KRW-BTC', CAST(:b AS numeric), 'both', "
                "'operator:test', 'non-finite budget')"
            ),
            {"b": budget},
        )


def _load_migration(name: str):
    path = Path(__file__).resolve().parents[2] / "alembic/versions" / name
    spec = spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _two_rows_each_within_cap(db_session):
    """Two active rows, each at 2,000,000 KRW: the market total is 4,000,000 KRW."""
    actor = "operator:tests"
    await db_session.execute(text("SET LOCAL ROLE at_desk_login"))
    for symbol in (
        "REG" + uuid4().hex[:12].upper(),
        "REG" + uuid4().hex[:12].upper(),
    ):
        await change_watchlist(
            db_session,
            "us_day",
            symbol,
            WatchEntry.model_validate({"budget_krw": "2000000"}),
            actor=actor,
            reason="add",
            commit=True,
        )
    await db_session.execute(text("RESET ROLE"))
    return symbol


def _downgrade(sync_connection) -> None:
    migration = _load_migration("20261205_hk8499_watchlist_no_cap.py")
    with Operations.context(MigrationContext.configure(sync_connection)):
        migration.downgrade()


async def test_watchlist_cap_downgrade_refuses_over_cap_market(registry_db):
    """Each row is within 3,000,000 KRW but the active market total is over it: refuse."""
    db_session = registry_db
    await _two_rows_each_within_cap(db_session)
    connection = await db_session.connection()
    # Last statement in this test: the refused DDL leaves the transaction aborted.
    with pytest.raises(DBAPIError, match="market total"):
        await connection.run_sync(_downgrade)


async def test_watchlist_cap_downgrade_accepts_compliant_market_total(registry_db):
    """Once the active total is within 3,000,000 KRW the downgrade restores the cap."""
    db_session = registry_db
    second = await _two_rows_each_within_cap(db_session)
    await db_session.execute(text("SET LOCAL ROLE at_desk_login"))
    await change_watchlist(
        db_session,
        "us_day",
        second,
        WatchEntry.model_validate({"budget_krw": "1000000"}),
        actor="operator:tests",
        reason="reduce to compliant total",
        commit=True,
    )
    await db_session.execute(text("RESET ROLE"))
    connection = await db_session.connection()
    await connection.run_sync(_downgrade)

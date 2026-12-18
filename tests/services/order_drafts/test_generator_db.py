"""hk 8546 — the draft generator over real stored plans (CI database only).

Stores level-plan batches with the real plan store and runs the generator on
them inside one rolled-back transaction. This is where the generator's own SQL
runs (row-kind read, advisory locks, the read-only dry run), and where a second
run must find the stored ``numeric``, ``timestamptz`` and ``jsonb`` values equal
to the plan's and write nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import order_draft_generator as generator
from app.services.level_plans import held, rules, store
from app.services.level_plans.producer import MarketPlans
from app.services.level_plans.service import read_sell_board_symbols
from app.services.order_drafts import service
from tests._scoring_tables_lock import scoring_tables_lock
from tests.services.candidate_scoring.test_runs_db import _migrate as _migrate_scoring
from tests.services.level_plans.test_held import _held, _peak_bars, _request
from tests.services.level_plans.test_store_db import _newest_now, _symbol
from tests.services.order_drafts.test_order_drafts_db import DRAFTS, EVENTS, _run_step

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def conn(_bootstrap_test_schema):
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with scoring_tables_lock():
        async with engine.connect() as connection:
            try:
                await connection.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
                await connection.execute(text(f"DROP TABLE IF EXISTS {EVENTS} CASCADE"))
                await connection.execute(text(f"DROP TABLE IF EXISTS {DRAFTS} CASCADE"))
                await connection.execute(
                    text("DROP FUNCTION IF EXISTS review.reject_order_draft_mutation()")
                )
                await connection.run_sync(_run_step, "upgrade")
                yield connection
            finally:
                await connection.rollback()


def _plans(symbols: tuple[str, str], now: datetime):
    """A live buy plan and a live reduce plan, as the producer's rules make them."""
    buy_symbol, held_symbol = symbols

    def request(symbol: str):
        # hk 9124: the peak bars' own volume (100) is a thin stock the liquidity cap
        # would refuse; this test is about draft generation, so the bars are liquid.
        return _request(
            tuple(replace(b, volume=Decimal("100000000")) for b in _peak_bars(now)),
            symbol=symbol,
            cutoff=now,
            observed_at=now,
            expires_at=now + timedelta(days=7),
            watchlist=rules.WatchlistBound(
                market="kr",
                symbol=symbol,
                budget_krw=Decimal("1500000"),
                allowed_side="both",
            ),
        )

    buy = rules.build_plan(request(buy_symbol))
    reduce = held.plan_held(request(held_symbol), _held(session_date=now.date()))
    assert buy.state == "active" and not buy.mock_only
    assert reduce.plan.state == "active" and not reduce.plan.mock_only
    inputs = {
        buy_symbol: {"scoring_row_kind": "add_on", "scoring_board": "buy"},
        held_symbol: {"held": reduce.record, "scoring_board": "sell"},
    }
    return buy, reduce.plan, inputs


async def test_generator_round_trip_on_stored_plans(conn) -> None:
    def factory() -> AsyncSession:
        return AsyncSession(bind=conn, join_transaction_mode="create_savepoint")

    symbols = (_symbol(), _symbol())
    buy_symbol, held_symbol = symbols
    async with factory() as db:
        now = await _newest_now(db)
    buy, reduce, inputs = _plans(symbols, now)
    minute = 0
    # a proving batch (hk 8581): without it nothing is withdrawn as plan_absent
    proving = {"scoring_run_id": str(uuid4()), "holdings_state": "ok"}
    # hk 9129: the generator verifies the batch's run is a stored kr run.
    await conn.execute(
        text("DROP TABLE IF EXISTS review.candidate_scoring_runs CASCADE")
    )
    await conn.execute(
        text("DROP FUNCTION IF EXISTS review.reject_candidate_scoring_mutation()")
    )
    await conn.run_sync(_migrate_scoring)
    await conn.execute(
        text(
            """
            INSERT INTO review.candidate_scoring_runs
                (id, market, venue, session, cutoff_at, payload)
            VALUES (CAST(:id AS uuid), 'kr', 'KRX', 'closed', now(), '{}'::jsonb)
            """
        ),
        {"id": proving["scoring_run_id"]},
    )

    async def publish(*plans, params: dict | None = None) -> None:
        nonlocal minute
        minute += 1
        at = now + timedelta(minutes=minute)
        async with factory() as db, db.begin():
            await store.insert_batch(
                db,
                MarketPlans(
                    market="kr",
                    observed_at=at,
                    cutoff_at=at,
                    session_date=at.date(),
                    rules_version="level-plan-v1",
                    params={"top_n": 20, **proving, **(params or {})},
                    watchlist_state="present",
                    warnings=(),
                    plans=plans,
                    inputs={plan.symbol: inputs[plan.symbol] for plan in plans},
                ),
            )

    async def generate(*, commit: bool) -> dict:
        report = await generator.generate(factory, ("kr",), commit=commit, now=now)
        assert report["failures"] == {}
        return report["markets"]["kr"]

    async def count() -> int:
        return await conn.scalar(text(f"SELECT count(*) FROM {DRAFTS}"))

    await publish(buy, reduce)
    buy_keys = [f"gen:kr:{buy_symbol}:buy:{m}" for m in ("kis_live", "toss_live")]
    sell_keys = [f"gen:kr:{held_symbol}:sell:{m}" for m in ("kis_live", "toss_live")]

    # The dry run makes its transaction read only; here that is a savepoint of the
    # test's own transaction, so roll it back to be writable again.
    dry_run = await conn.begin_nested()
    preview = await generate(commit=False)
    assert sorted(line["draft_key"] for line in preview["saves"]) == sorted(
        buy_keys + sell_keys
    )
    assert await count() == 0
    await dry_run.rollback()

    first = await generate(commit=True)
    assert len(first["saves"]) == 4 and first["refused"] == []
    async with factory() as db:
        (bought,) = await service.get_draft(db, buy_keys[0], now=now)
        (sold,) = await service.get_draft(db, sell_keys[0], now=now)
    assert (bought.kind, bought.side, bought.source) == ("add_on", "buy", "generator")
    assert (sold.kind, sold.side, sold.reduce_basis) == (
        "reduce",
        "sell",
        "swing_resistance",
    )
    assert Decimal(sold.limit_price) == reduce.sell_target_price
    assert bought.source_ref["plan_version"] == 1

    again = await generate(commit=True)
    assert again["saves"] == [] and again["withdrawals"] == []
    assert again["unchanged"] == 4
    assert await count() == 4

    # holdings unread: the batch leaves the held symbol out and names it
    await publish(
        buy,
        params={
            "held": {
                "skipped_reason": "holdings_read_failed",
                "skipped_symbols": [held_symbol],
            }
        },
    )
    unread = await generate(commit=True)
    assert unread["withdrawals"] == [] and unread["kept_holdings_unread"] == 2
    assert await count() == 4

    # the held symbol leaves the batch, then returns on the same plan version
    await publish(buy)
    gone = await generate(commit=True)
    assert [w["reason"] for w in gone["withdrawals"]] == ["plan_absent"] * 2
    await publish(buy, reduce)
    back = await generate(commit=True)
    assert sorted(line["draft_key"] for line in back["saves"]) == sell_keys
    assert {line["plan_version"] for line in back["saves"]} == {1}

    # an operator withdrawal stays, even when the plan version advances
    async with factory() as db, db.begin():
        await service.withdraw_draft(db, buy_keys[0], actor="operator:robin", now=now)
    await publish(replace(buy, quantity=buy.quantity + 1), reduce)
    changed = await generate(commit=True)
    assert changed["kept_withdrawn"] == [buy_keys[0]]
    assert [line["draft_key"] for line in changed["saves"]] == [buy_keys[1]]
    assert changed["saves"][0]["plan_version"] == 2

    # hk 9129 race: the follower pinned the committed batch, then a screener
    # build stores an unscored batch. The pin still drafts from the scored one;
    # the unpinned read of the newest batch refuses and writes nothing.
    pinned_id = await conn.scalar(
        text("SELECT max(id) FROM public.level_plan_batches WHERE market = 'kr'")
    )
    run_id = proving.pop("scoring_run_id")
    await publish(buy)
    before = await count()
    report = await generator.generate(factory, ("kr",), commit=True, now=now)
    assert report["failures"] == {"kr": "batch_link:batch_unscored"}
    pinned = await generator.generate(
        factory,
        ("kr",),
        commit=True,
        now=now,
        batches={"kr": pinned_id},
        runs={"kr": run_id},
    )
    assert pinned["failures"] == {}
    assert await count() == before


async def test_sell_board_symbols_of_a_stored_scoring_run(conn) -> None:
    await conn.execute(
        text("DROP TABLE IF EXISTS review.candidate_scoring_runs CASCADE")
    )
    await conn.execute(
        text("DROP FUNCTION IF EXISTS review.reject_candidate_scoring_mutation()")
    )
    await conn.run_sync(_migrate_scoring)
    run_id = uuid4()
    await conn.execute(
        text(
            """
            INSERT INTO review.candidate_scoring_runs
                (id, market, venue, session, cutoff_at, payload)
            VALUES (:id, 'kr', 'KRX', 'closed', now(), CAST(:payload AS jsonb))
            """
        ),
        {
            "id": run_id,
            "payload": '{"buy": [{"symbol": "005930"}], '
            '"sell": [{"symbol": "234567"}, {"symbol": "000660"}]}',
        },
    )
    async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint") as db:
        assert await read_sell_board_symbols(db, str(run_id)) == {"234567", "000660"}
        assert await read_sell_board_symbols(db, str(uuid4())) == frozenset()

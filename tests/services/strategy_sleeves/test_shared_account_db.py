"""hk 5421: the shared-account lock and the sleeves read on the test database.

Runs in CI against the run-owned test database (never a production database).
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
from app.services.kiwoom_mock_order_ledger_service import KiwoomMockPlaceRecorder
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.strategy_sleeves.db_support import SleeveSeed, raw

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest_asyncio.fixture
async def seed(db_session):
    helper = SleeveSeed(db_session)
    try:
        yield helper
    finally:
        await helper.cleanup()


async def test_the_kiwoom_mock_us_combination_is_accepted(db_session, seed) -> None:
    sleeve = await seed.sleeve(
        account_mode="kiwoom_mock_us",
        market="equity_us",
        rule_id="rob1458.us_near_market_entry",
    )
    assert (sleeve.account_mode, sleeve.market, sleeve.currency) == (
        "kiwoom_mock_us",
        "equity_us",
        "USD",
    )
    with pytest.raises(DBAPIError, match="account_market"):
        await raw(
            db_session,
            "INSERT INTO review.strategy_sleeves (sleeve_key, rule_id, "
            "account_mode, market, currency, created_by) "
            "VALUES ('never-us-kr', 'rob1458.kr_cut_minus20', 'kiwoom_mock_us', "
            "'equity_kr', 'KRW', 'test')",
        )
    await db_session.rollback()


async def test_the_sleeves_read_covers_only_this_accounts_sleeves(seed) -> None:
    kr_a = await seed.sleeve(account_mode="kiwoom_mock", market="equity_kr")
    kr_b = await seed.sleeve(
        account_mode="kiwoom_mock", market="equity_kr", state="paused"
    )
    us = await seed.sleeve(
        account_mode="kiwoom_mock_us",
        market="equity_us",
        rule_id="rob1458.us_near_market_entry",
    )
    await seed.proposal(
        sleeve_id=kr_a.id,
        symbol="005930",
        side="buy",
        account_mode="kiwoom_mock",
        market="equity_kr",
    )

    stakes = await KiwoomMockPlaceRecorder(
        AsyncSessionLocal
    ).load_shared_account_stakes(symbol="005930", exclude_rung_id=None)

    by_id = {stake.sleeve_id: stake for stake in stakes}
    assert {kr_a.id, kr_b.id} <= set(by_id)
    assert us.id not in by_id
    # A proposal still awaiting approval is not an order at the broker.
    assert by_id[kr_a.id].held == 0
    assert not by_id[kr_a.id].has_stake
    assert by_id[kr_a.id].state == "live"
    assert by_id[kr_b.id].state == "paused"


async def test_a_second_place_on_the_account_waits_for_the_first() -> None:
    first = KiwoomMockPlaceRecorder(AsyncSessionLocal)
    second = KiwoomMockPlaceRecorder(AsyncSessionLocal)
    other_account = KiwoomMockPlaceRecorder(
        AsyncSessionLocal, account_mode="kiwoom_mock_us"
    )
    order: list[str] = []

    async def _second() -> None:
        async with second.account_exclusive():
            order.append("second")

    async with first.account_exclusive():
        order.append("first")
        waiting = asyncio.create_task(_second())
        await asyncio.sleep(0.5)
        assert not waiting.done()  # blocked on the same account's lock
        # The US account is another account: its lock does not wait.
        async with other_account.account_exclusive():
            order.append("us")
        order.append("first-done")
    await asyncio.wait_for(waiting, timeout=10)
    assert order == ["first", "us", "first-done", "second"]

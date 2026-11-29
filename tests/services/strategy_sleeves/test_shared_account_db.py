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


async def test_a_sleeve_send_record_is_durable_and_a_released_one_does_not_count(
    db_session, seed
) -> None:
    """r4730918300: the send record is insert-only; a released send is not counted."""
    import uuid
    from decimal import Decimal

    import sqlalchemy as sa

    from app.models.strategy_sleeves import KiwoomMockSleeveSend

    sleeve = await seed.sleeve(account_mode="kiwoom_mock", market="equity_kr")
    group = await seed.proposal(
        sleeve_id=sleeve.id,
        symbol="005930",
        side="buy",
        quantity="3",
        limit_price="100",
        account_mode="kiwoom_mock",
        market="equity_kr",
    )
    rung_id = int(
        (
            await db_session.execute(
                sa.text(
                    "SELECT id FROM review.order_proposal_rungs WHERE proposal_pk = :p"
                ),
                {"p": group.id},
            )
        ).scalar_one()
    )
    key = f"kwoomm-test-{uuid.uuid4().hex[:16]}"
    recorder = KiwoomMockPlaceRecorder(AsyncSessionLocal)
    try:
        await recorder.record_sleeve_send(
            sleeve_id=sleeve.id,
            rung_id=rung_id,
            client_order_id=key,
            symbol="005930",
            side="buy",
            quantity=Decimal("3"),
            price=Decimal("100"),
        )
        # A retry of the same key keeps the first row.
        await recorder.record_sleeve_send(
            sleeve_id=sleeve.id,
            rung_id=rung_id,
            client_order_id=key,
            symbol="005930",
            side="buy",
            quantity=Decimal("3"),
            price=Decimal("100"),
        )
        stakes = await recorder.load_shared_account_stakes(
            symbol="005930", exclude_rung_id=None
        )
        stake = {s.sleeve_id: s for s in stakes}[sleeve.id]
        # No ledger row and no reservation: released as not sent, so it does not
        # count and does not block.
        assert stake.used == 0 and not stake.has_stake
        with pytest.raises(DBAPIError, match="insert-only"):
            await raw(
                db_session,
                "UPDATE review.kiwoom_mock_sleeve_sends SET quantity = 1 "
                "WHERE client_order_id = :k",
                k=key,
            )
        await db_session.rollback()
    finally:
        await db_session.execute(
            sa.text("SET LOCAL session_replication_role = replica")
        )
        await db_session.execute(
            sa.delete(KiwoomMockSleeveSend).where(
                KiwoomMockSleeveSend.client_order_id == key
            )
        )
        await db_session.commit()

"""hk 8793 — the Binance Spot Demo account against the run-owned test database (CI).

What only the database proves: the v3 CHECK admits the decimal-USDT level-plan shape
and refuses a mixed one, the child journal trigger admits the account's closed
``not_sent`` reasons and no others, and the real store writes the outcome once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.services.execution_intent_gateway.binance_demo_store import BinanceDemoStore
from app.services.execution_intent_gateway.decisions import ChildState
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.execution_intent_gateway.support import journal_tables_lock

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ACCOUNT_REF = "binance_spot_demo:sha256:" + "c" * 64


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


def _values(intent_id: UUID, **overrides: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "id": intent_id,
        "schema_version": 3,
        "strategy": "level_plan_e1.level-plan-v2-rule-1",
        "account": "binance_spot_demo",
        "venue": "binance",
        "symbol": "BTCUSDT",
        "side": "buy",
        "max_quantity": None,
        "max_notional_krw": 100 * 10**8,
        "limit_price_krw": 50_000 * 10**8,
        "max_slippage_bps": 0,
        "position_at_authorization": None,
        "min_position_after": None,
        "max_position_after": None,
        "max_quantity_decimal": Decimal("0.002"),
        "position_at_authorization_decimal": Decimal("0"),
        "min_position_after_decimal": Decimal("0"),
        "max_position_after_decimal": Decimal("0.002"),
        "policy_version": "level-plan-e1-binance-demo-v1",
        "authorization_ref": "level-plan:9:4",
        "decision_ref": "level-plan:9:4",
        "expires_at": now + timedelta(hours=1),
        "intent_digest": "d",
        "plan_version": 4,
        "plan_account_ref": ACCOUNT_REF,
        "plan_venue": "BINANCE",
        "plan_session": "crypto_24h",
        "invalidation_price_krw": 48_000 * 10**8,
        "level_plan_id": 9,
        "level_plan_batch_id": 3,
        "level_plan_side": "buy",
    }
    values.update(overrides)
    return values


async def _insert_intent(values: dict[str, Any]) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(insert(ExecutionIntent).values(**values))
        await session.commit()


async def _insert_child(intent_id: UUID, key: str) -> int:
    async with AsyncSessionLocal() as session:
        row = ExecutionChildRequest(
            intent_id=intent_id,
            idempotency_key=key,
            request_digest="r" * 64,
            action="submit",
            quantity=None,
            quantity_decimal=Decimal("0.002"),
            limit_price_krw=50_000 * 10**8,
            state="sending",
        )
        session.add(row)
        await session.flush()
        child_id = row.id
        await session.commit()
        return child_id


async def test_the_check_admits_the_decimal_usdt_shape_and_refuses_a_mixed_one() -> (
    None
):
    await _insert_intent(_values(uuid4()))
    for override in (
        {"max_quantity": 3},  # an integer quantity belongs to the other accounts
        {"max_quantity_decimal": None},
        {"level_plan_side": "reduce"},
        {"side": "sell"},
        {"invalidation_price_krw": 50_000 * 10**8},  # not below the limit
        {"venue": "krx"},
        {"plan_session": "krx_regular"},
    ):
        with pytest.raises(DBAPIError):
            await _insert_intent(_values(uuid4(), **override))


async def test_the_child_journal_admits_only_the_accounts_not_sent_reasons() -> None:
    intent_id = uuid4()
    await _insert_intent(_values(intent_id))
    store = BinanceDemoStore(AsyncSessionLocal)
    good = await _insert_child(intent_id, "lps:" + "1" * 32)
    assert await store.finish(
        good,
        state=ChildState.NOT_SENT,
        broker_order_id=None,
        result={"status": "not_sent"},
        now=datetime.now(UTC),
        refusal_reason="demo_unavailable",
    )
    bad = await _insert_child(intent_id, "lps:" + "2" * 32)
    with pytest.raises(DBAPIError):
        await store.finish(
            bad,
            state=ChildState.NOT_SENT,
            broker_order_id=None,
            result={},
            now=datetime.now(UTC),
            refusal_reason="kill_switch_engaged",
        )


async def test_the_outcome_is_recorded_once_and_a_sending_row_is_the_only_target() -> (
    None
):
    intent_id = uuid4()
    await _insert_intent(_values(intent_id))
    store = BinanceDemoStore(AsyncSessionLocal)
    child_id = await _insert_child(intent_id, "lps:" + "3" * 32)
    now = datetime.now(UTC)
    assert await store.finish(
        child_id,
        state=ChildState.ACCEPTED,
        broker_order_id="777",
        result={"status": "submitted"},
        now=now,
    )
    assert not await store.finish(
        child_id,
        state=ChildState.UNCERTAIN,
        broker_order_id=None,
        result={},
        now=now,
    )
    async with AsyncSessionLocal() as session:
        state = await session.scalar(
            select(ExecutionChildRequest.state).where(
                ExecutionChildRequest.id == child_id
            )
        )
    assert state == "accepted"


async def test_prior_unsettled_follows_the_hk_8701_ledger_not_the_journal() -> None:
    first, second = uuid4(), uuid4()
    await _insert_intent(_values(first))
    await _insert_intent(_values(second, level_plan_id=10))
    child_id = await _insert_child(first, "lps:" + "4" * 32)
    store = BinanceDemoStore(AsyncSessionLocal)
    await store.finish(
        child_id,
        state=ChildState.UNCERTAIN,
        broker_order_id=None,
        result={"client_order_id": "bdm-" + "e" * 24},
        now=datetime.now(UTC),
    )
    intent = await store.read_intent(second)
    assert intent is not None
    # An uncertain child with no settled ledger row blocks the symbol.
    assert (await store.facts_before_send(intent)).prior_unsettled is True


async def _ledger_row(
    cid: str, *, side: str, filled: str | None, broker_id: str | None
) -> None:
    """One hk 8701 ledger row, written through the real ledger service."""
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    now = datetime.now(UTC)
    async with AsyncSessionLocal() as session:
        service = BinanceDemoLedgerService(session)
        instrument = await service.resolve_or_create_instrument(
            venue="binance",
            product="spot",
            venue_symbol="BTCUSDT",
            base_asset="BTC",
            quote_asset="USDT",
        )
        await service.record_planned(
            instrument_id=instrument,
            product="spot",
            venue_host="demo-api.binance.com",
            client_order_id=cid,
            side=side,
            order_type="LIMIT",
            qty=Decimal("0.002"),
            price=Decimal("50000"),
            now=now,
        )
        await service.record_previewed(client_order_id=cid, now=now)
        await service.record_validated(client_order_id=cid, now=now)
        await service.record_submitted(
            client_order_id=cid, broker_order_id=broker_id or "1", now=now
        )
        if filled is not None:
            await service.record_filled(
                client_order_id=cid,
                now=now,
                extra_metadata_merge={"filled_qty": filled},
            )
        await session.commit()


async def test_the_ledger_joined_reads_run_against_the_real_tables() -> None:
    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )

    reads = SqlBinanceDemoReads(AsyncSessionLocal)
    intent_id = uuid4()
    await _insert_intent(_values(intent_id))
    child_id = await _insert_child(intent_id, "lps:" + "5" * 32)
    cid = "bdm-" + "5" * 24
    store = BinanceDemoStore(AsyncSessionLocal)
    await store.finish(
        child_id,
        state=ChildState.ACCEPTED,
        broker_order_id="1",
        result={"client_order_id": cid},
        now=datetime.now(UTC),
    )
    # An accepted child whose ledger row is not yet settled still blocks the symbol.
    await _ledger_row(cid, side="BUY", filled=None, broker_id="1")
    other = uuid4()
    assert await reads.prior_unsettled("BTCUSDT", exclude=other) is True
    assert await reads.proven_net_quantity("BTCUSDT") == Decimal(0)
    # The fill is proven by the booked ledger row (filled), not by the journal.
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    async with AsyncSessionLocal() as session:
        await BinanceDemoLedgerService(session).record_filled(
            client_order_id=cid,
            now=datetime.now(UTC),
            extra_metadata_merge={"filled_qty": "0.002"},
        )
        await session.commit()
    assert await reads.proven_net_quantity("BTCUSDT") == Decimal("0.002")
    assert await reads.prior_unsettled("BTCUSDT", exclude=other) is False
    assert await reads.executor_owns_plan("BTCUSDT", 4) is False
    # A fully sent intent holds nothing; an intent with no child holds its whole room.
    unsent = uuid4()
    await _insert_intent(_values(unsent, level_plan_id=11))
    reserved = await reads.reserved_notional_e8(now=datetime.now(UTC), exclude=other)
    assert reserved == 100 * 10**8
    assert await reads.reserved_notional_e8(now=datetime.now(UTC), exclude=unsent) == 0

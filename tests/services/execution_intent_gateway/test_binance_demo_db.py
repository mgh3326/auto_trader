"""hk 8793 — the Binance Spot Demo account against the run-owned test database (CI).

What only the database proves: the v3 CHECK admits the decimal-USDT level-plan shape
and refuses a mixed one, the child journal trigger admits the account's closed
``not_sent`` reasons and no others, and the real store writes the outcome once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError

from app.core.binance_demo_ids import client_order_id_sql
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
async def _cleanup(binance_demo_reservation_lock) -> Any:
    async with journal_tables_lock():
        try:
            yield
        finally:
            async with AsyncSessionLocal() as session:
                # Delete only lower rows corresponding to these E1 fixtures.
                await session.execute(
                    text(
                        "DELETE FROM binance_demo_order_ledger WHERE client_order_id IN "
                        f"(SELECT {client_order_id_sql('c')} "
                        "FROM review.execution_child_requests c)"
                    )
                )
                await session.execute(
                    text(
                        "TRUNCATE review.execution_child_requests, review.execution_intents"
                    )
                )
                await session.commit()


@pytest_asyncio.fixture(autouse=True)
async def _registry(_cleanup) -> Any:
    """Install the production registry view for the committed multi-session tests."""
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261130_hk7454_registry.py"
    )
    spec = spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    def apply(connection, operation):
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    async with engine.begin() as connection:
        installed = not await connection.scalar(
            text("SELECT to_regclass('public.strategy_registry_current') IS NOT NULL")
        )
        if installed:
            await connection.run_sync(apply, migration.upgrade)
    try:
        yield
    finally:
        if installed:
            async with engine.begin() as connection:
                await connection.run_sync(apply, migration.downgrade)


@pytest_asyncio.fixture
async def _roundtrip_strategy(_registry):
    from app.services.level_plans import trigger_rules
    from app.services.strategy_registry import StrategyEvent, append_strategy_event

    async with AsyncSessionLocal.begin() as session:
        version = await append_strategy_event(
            session,
            StrategyEvent(
                strategy_id=f"level_plan_e1.{trigger_rules.RULE_VERSION}",
                code_sha="a" * 40,
                markets=["binance"],
                price_inputs=[],
                non_price_inputs=[],
                stage="mock_running",
                evidence_refs=["test/hk-8823"],
                metrics={},
            ),
        )
    try:
        yield
    finally:
        # Registry history is append-only. Remove only this synthetic fixture
        # event before _registry downgrades the migration in the run-owned DB.
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "ALTER TABLE public.strategy_stage_events "
                    "DISABLE TRIGGER reject_history_mutation"
                )
            )
            await connection.execute(
                text(
                    "DELETE FROM public.strategy_stage_events WHERE version = :version"
                ),
                {"version": version},
            )
            await connection.execute(
                text(
                    "ALTER TABLE public.strategy_stage_events "
                    "ENABLE TRIGGER reject_history_mutation"
                )
            )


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


FINGERPRINT = ACCOUNT_REF.split(":", 1)[1]


async def _ledger_row(
    key: str,
    *,
    side: str,
    broker_id: str | None = "1",
    filled: str | None = None,
    fingerprint: str = FINGERPRINT,
    parent_client_order_id: str | None = None,
    e1_claim: bool = True,
    base_net_quantity: str | None = None,
) -> str:
    """One hk 8701 ledger row for the E1 child ``key``, through the real service."""
    from app.core.binance_demo_ids import (
        e1_client_order_id,
    )
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    cid = e1_client_order_id(key)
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
            parent_client_order_id=parent_client_order_id,
            extra_metadata={
                "credential_fingerprint": fingerprint,
                "source": "hk8701-binance-demo-mcp",
                "e1_claim": e1_claim,
            },
            now=now,
        )
        await service.record_previewed(client_order_id=cid, now=now)
        await service.record_validated(client_order_id=cid, now=now)
        if broker_id is not None:
            await service.record_submitted(
                client_order_id=cid, broker_order_id=broker_id, now=now
            )
        if filled is not None:
            await service.record_filled(
                client_order_id=cid,
                now=now,
                extra_metadata_merge={
                    "filled_qty": filled,
                    "base_net_quantity": base_net_quantity or filled,
                    "fill_evidence": {"source": "order_query+myTrades"},
                },
            )
        await session.commit()
    return cid


async def _accepted_child(intent_id: UUID, key: str) -> None:
    child_id = await _insert_child(intent_id, key)
    assert await BinanceDemoStore(AsyncSessionLocal).finish(
        child_id,
        state=ChildState.ACCEPTED,
        broker_order_id="1",
        result={"status": "submitted"},  # no client_order_id: the join derives it
        now=datetime.now(UTC),
    )


async def test_the_python_and_sql_client_order_ids_agree() -> None:
    from app.core.binance_demo_ids import (
        client_order_id_sql,
        e1_client_order_id,
    )

    key = "lps:" + "9" * 32
    async with AsyncSessionLocal() as session:
        sql = await session.scalar(
            text(
                f"SELECT {client_order_id_sql('c')} "
                "FROM (SELECT CAST(:key AS text) AS idempotency_key) c"
            ),
            {"key": key},
        )
    assert sql == e1_client_order_id(key)


async def test_e1_claim_is_visible_to_python_before_the_lower_root_exists() -> None:
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    symbol = "TEST" + uuid4().hex[:6].upper() + "USDT"
    intent_id = uuid4()
    await _insert_intent(_values(intent_id, symbol=symbol))
    async with AsyncSessionLocal() as session:
        assert not await BinanceDemoLedgerService(session).has_e1_entry_exposure(symbol)
    await _insert_child(intent_id, "lps:" + uuid4().hex)
    async with AsyncSessionLocal() as session:
        ledger = BinanceDemoLedgerService(session)
        assert await ledger.has_e1_entry_exposure(symbol)
        assert not await ledger.has_e1_entry_exposure(symbol + "X")


async def test_python_entry_exposure_requires_a_claim_or_sellable_position() -> None:
    from dataclasses import asdict, replace

    from app.models.mock_strategy import MockStrategyOrder
    from app.services.execution_intent_gateway.binance_demo_store import (
        python_entry_exposure,
    )
    from app.services.level_plan_mock_executor.journal import leg_intent
    from tests.services.execution_intent_gateway.binance_demo_support import FILTERS
    from tests.services.level_plan_mock_executor.helpers import plan

    filters = replace(FILTERS, max_price=Decimal("1000000"))
    symbol = "TEST" + uuid4().hex[:6].upper() + "USDT"
    previous = plan(symbol=symbol, plan_id=uuid4().int % 10**12 + 1, version=3)

    def row(leg, side):
        return MockStrategyOrder(
            **asdict(
                leg_intent(
                    venue="binance_spot_demo",
                    account_ref=ACCOUNT_REF,
                    plan=previous,
                    leg=leg,
                    seq=0,
                    side=side,
                    qty=Decimal("1"),
                    price=Decimal("10"),
                    recorded_at=datetime.now(UTC),
                )
            ),
            status="planned",
        )

    async with AsyncSessionLocal() as session:
        entry = row("entry", "buy")
        session.add(entry)
        await session.flush()
        assert not await python_entry_exposure(session, symbol, filters)
        entry.status = "sending"
        await session.flush()
        assert await python_entry_exposure(session, symbol, filters)
        assert not await python_entry_exposure(session, symbol + "X", filters)
        entry.status = "filled"
        entry.meta = {**entry.meta, "filled_qty": "1", "net_qty": "0.9989999"}
        await session.flush()
        assert await python_entry_exposure(session, symbol, filters)
        close = row("target", "sell")
        close.qty = Decimal("0.99899")
        close.status = "filled"
        close.meta = {**close.meta, "filled_qty": "0.99899"}
        session.add(close)
        await session.flush()
        assert not await python_entry_exposure(session, symbol, filters)


async def test_registry_lock_survives_until_the_send_scope_exits() -> None:
    intent_id = uuid4()
    key = "lps:" + "8" * 32
    await _insert_intent(_values(intent_id))
    child_id = await _insert_child(intent_id, key)
    store = BinanceDemoStore(AsyncSessionLocal)
    intent = await store.read_intent(intent_id)
    assert intent is not None

    async def can_lock_registry() -> bool:
        async with AsyncSessionLocal() as another_session:
            return bool(
                await another_session.scalar(
                    text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 7454))"
                    ),
                    {"key": f"strategy:{intent.strategy}"},
                )
            )

    async with store.hold_send_facts(intent, key, child_id) as facts:
        assert facts is not None
        assert not await can_lock_registry()
    assert await can_lock_registry()


async def test_send_scope_blocks_publication_that_omits_the_symbol() -> None:
    from app.services.level_plans.producer import MarketPlans
    from app.services.level_plans.store import insert_batch

    intent_id = uuid4()
    key = "lps:" + "7" * 32
    await _insert_intent(_values(intent_id))
    child_id = await _insert_child(intent_id, key)
    store = BinanceDemoStore(AsyncSessionLocal)
    intent = await store.read_intent(intent_id)
    assert intent is not None
    now = datetime.now(UTC)
    empty = MarketPlans("binance", now, now, now.date(), "test", {}, "absent", (), ())
    async with store.hold_send_facts(intent, key, child_id):
        async with AsyncSessionLocal() as publisher:
            await publisher.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await insert_batch(publisher, empty)
    async with AsyncSessionLocal() as publisher:
        assert await insert_batch(publisher, empty) > 0
        await publisher.rollback()


async def test_unclaimed_recovery_keeps_a_child_if_a_claim_has_committed() -> None:
    intent_id = uuid4()
    key = "lps:" + "6" * 32
    await _insert_intent(_values(intent_id))
    child_id = await _insert_child(intent_id, key)
    store = BinanceDemoStore(AsyncSessionLocal)
    await _ledger_row(key, side="BUY", broker_id=None)
    # The resolver's earlier absent snapshot cannot release this child now.
    assert not await store.finish_unclaimed(
        child_id, intent_id=intent_id, child_key=key, now=datetime.now(UTC)
    )
    assert (await store.read_children(intent_id))[0].state is ChildState.SENDING


async def test_released_child_cannot_claim() -> None:
    intent_id = uuid4()
    key = "lps:" + "5" * 32
    await _insert_intent(_values(intent_id))
    child_id = await _insert_child(intent_id, key)
    store = BinanceDemoStore(AsyncSessionLocal)
    assert await store.finish_unclaimed(
        child_id, intent_id=intent_id, child_key=key, now=datetime.now(UTC)
    )
    async with AsyncSessionLocal() as session:
        assert not await store._lock_sending_child(
            session, intent_id, child_id, key, shared=True
        )


@pytest.mark.parametrize(
    ("outcome", "remaining"),
    [
        ("filled", Decimal(0)),
        ("partial", Decimal("0.001")),
        ("zero_fill", Decimal("0.002")),
        ("unproven_cancel", Decimal(0)),
    ],
)
async def test_the_proven_pool_is_account_bound_and_shared_by_every_leg(
    outcome: str, remaining: Decimal
) -> None:
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )

    reads = SqlBinanceDemoReads(AsyncSessionLocal)
    buy, target, stop = uuid4(), uuid4(), uuid4()
    await _insert_intent(_values(buy))
    buy_key = "lps:" + "a" * 32
    from app.core.binance_demo_ids import (
        e1_client_order_id,
    )

    root_id = e1_client_order_id(buy_key)
    sell = {
        "authorization_ref": f"level-plan:9:4:root:{root_id}",
        "side": "sell",
        "level_plan_side": "reduce",
        "level_plan_leg": "target",
        "level_plan_delivery": "trigger",
        "limit_price_krw": 52_000 * 10**8,
        "max_notional_krw": 110 * 10**8,  # >= quantity x limit (0.002 x 52,000)
        "invalidation_price_krw": None,
        "position_at_authorization_decimal": Decimal("0.002"),
        "min_position_after_decimal": Decimal("0"),
        "max_position_after_decimal": Decimal("0.002"),
    }
    await _insert_intent(_values(target, level_plan_id=10, **sell))
    await _insert_intent(
        _values(stop, level_plan_id=11, **{**sell, "level_plan_leg": "stop"})
    )
    await _accepted_child(buy, "lps:" + "a" * 32)
    buy_cid = await _ledger_row("lps:" + "a" * 32, side="BUY", filled="0.002")
    assert await reads.proven_net_quantity("BTCUSDT", ACCOUNT_REF) == Decimal("0.002")
    # Another demo account's credentials see none of it.
    other = "binance_spot_demo:sha256:" + "0" * 64
    assert await reads.proven_net_quantity("BTCUSDT", other) == Decimal(0)
    # A pending target sell holds its whole quantity: the stop cannot reuse the fill.
    await _accepted_child(target, "lps:" + "b" * 32)
    sell_cid = await _ledger_row(
        "lps:" + "b" * 32,
        side="SELL",
        broker_id="2" if outcome in {"filled", "partial"} else None,
        parent_client_order_id=buy_cid,
    )
    assert await reads.proven_net_quantity("BTCUSDT", ACCOUNT_REF) == Decimal(0)
    store = BinanceDemoStore(AsyncSessionLocal)
    stop_intent = await store.read_intent(stop)
    assert stop_intent is not None
    facts = await store.facts_before_send(stop_intent, "lps:" + "c" * 32)
    assert facts.remaining_proven == Decimal(0)
    # A settled target only returns the quantity the broker evidence released.
    async with AsyncSessionLocal() as session:
        ledger = BinanceDemoLedgerService(session)
        if outcome in {"filled", "partial"}:
            await ledger.record_filled(
                client_order_id=sell_cid,
                now=datetime.now(UTC),
                extra_metadata_merge={
                    "filled_qty": "0.002" if outcome == "filled" else "0.001",
                    "base_net_quantity": "0.002" if outcome == "filled" else "0.001",
                    "fill_evidence": {"source": "order_query+myTrades"},
                },
            )
        else:
            await ledger.record_cancelled(
                client_order_id=sell_cid,
                now=datetime.now(UTC),
                broker_order_id="2" if outcome == "zero_fill" else None,
                extra_metadata_merge={
                    "send_state": "cancelled",
                    "cancel_evidence": {
                        "broker_status": "EXPIRED",
                        "executed_qty": "0",
                    },
                }
                if outcome == "zero_fill"
                else None,
            )
        await session.commit()
    assert await reads.proven_net_quantity("BTCUSDT", ACCOUNT_REF) == remaining
    assert (await store.facts_before_send(stop_intent)).remaining_proven == remaining


async def test_the_resolver_scan_skips_settled_uncertain_children_and_resumes() -> None:
    from app.services.execution_intent_gateway.binance_demo_resolver import (
        resolve_unknown_children,
    )

    intent_id = uuid4()
    await _insert_intent(_values(intent_id))
    settled = await _insert_child(intent_id, "lps:" + "f" * 32)
    open_child = await _insert_child(intent_id, "lps:" + "0" * 32)
    store = BinanceDemoStore(AsyncSessionLocal)
    await store.finish(
        settled,
        state=ChildState.UNCERTAIN,
        broker_order_id=None,
        result={},
        now=datetime.now(UTC),
    )
    await _ledger_row("lps:" + "f" * 32, side="BUY", filled="0.002")

    async def reconcile(**_: Any) -> dict[str, Any]:
        return {"success": True, "results": [{}]}

    async def account() -> str | None:
        return ACCOUNT_REF

    rows, cursor = await resolve_unknown_children(
        AsyncSessionLocal, reconcile, account, apply=False
    )
    assert [r.child_id for r in rows] == [open_child] and cursor == open_child
    assert rows[0].outcome == "unresolved"  # no ledger row yet, too recent
    again, _ = await resolve_unknown_children(
        AsyncSessionLocal, reconcile, account, apply=False, after_id=cursor
    )
    assert again == []


@pytest.mark.parametrize("recovery_wins", [False, True])
async def test_root_bound_ioc_and_absence_recovery_share_the_dispatch_fence(
    monkeypatch,
    recovery_wins,
) -> None:
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.binance_demo_ids import (
        credential_fingerprint,
        e1_client_order_id,
    )
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.brokers.binance.spot_demo.mcp_orders import (
        LedgerScope,
        SpotDemoOrderService,
    )
    from app.services.execution_intent_gateway.binance_demo_decisions import (
        BinanceFacts,
    )
    from app.services.execution_intent_gateway.binance_demo_forwarder import (
        BinanceDemoForwarder,
    )
    from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
        FakeBinance,
        build_client,
    )
    from tests.services.execution_intent_gateway.binance_demo_support import (
        submit_request,
    )

    limited_engine = create_async_engine(
        engine.url, pool_size=2, max_overflow=0, pool_timeout=3
    )
    sessions = async_sessionmaker(limited_engine, expire_on_commit=False)
    store = BinanceDemoStore(sessions)
    fake = FakeBinance()
    send_paused = asyncio.Event()
    resume = asyncio.Event()
    now = datetime.now(UTC)
    service_now = now

    def client():
        return build_client(monkeypatch, fake)

    @asynccontextmanager
    async def sender_scope():
        async with sessions() as session:
            commits = 0

            async def commit():
                nonlocal commits
                await session.commit()
                commits += 1
                if commits == 3 and recovery_wins:
                    send_paused.set()  # E1 claim, preview and finally durable "sending".
                    await resume.wait()

            yield LedgerScope(
                BinanceDemoLedgerService(session), commit, session.rollback, session
            )

    @asynccontextmanager
    async def recovery_scope():
        async with sessions() as session:
            yield LedgerScope(
                BinanceDemoLedgerService(session),
                session.commit,
                session.rollback,
                session,
            )

    async def admit(session, intent, child_id, key, quantity, price):
        if not await store._lock_sending_child(
            session,
            intent.intent_id,
            child_id,
            key,
            shared=True,
            terms=(quantity, price),
        ):
            return "claim_ownership_lost"
        return None

    async def facts(*_):
        return BinanceFacts(4, False, False, remaining_proven=Decimal("0.002"))

    @asynccontextmanager
    async def send_facts(*_):
        if not recovery_wins:
            send_paused.set()  # The sender holds the exact lower row now.
            await resume.wait()
        yield await facts()

    sender = SpotDemoOrderService(
        client_factory=client,
        ledger_scope_factory=sender_scope,
        clock=lambda: service_now,
    )
    recovery = SpotDemoOrderService(
        client_factory=client,
        ledger_scope_factory=recovery_scope,
        clock=lambda: service_now,
    )
    forwarder = BinanceDemoForwarder(
        service_factory=lambda: sender,
        facts_before_send=facts,
        authorize_claim=admit,
        hold_send_facts=send_facts,
        client_factory=client,
        environment={"BINANCE_SPOT_DEMO_ENABLED": "true"},
        clock=lambda: now,
        reconcile_after_send=False,
    )
    try:
        account = await forwarder.current_account_ref()
        assert account is not None
        buy = uuid4()
        buy_key = "lps:" + "a" * 32
        await _insert_intent(_values(buy, plan_account_ref=account))
        await _accepted_child(buy, buy_key)
        root = await _ledger_row(
            buy_key,
            side="BUY",
            filled="0.002",
            fingerprint=credential_fingerprint(account),
        )

        intent_id = uuid4()
        await _insert_intent(
            _values(
                intent_id,
                plan_account_ref=account,
                side="sell",
                level_plan_side="reduce",
                level_plan_leg="target",
                level_plan_delivery="trigger",
                invalidation_price_krw=None,
                authorization_ref=f"level-plan:9:4:root:{root}",
                position_at_authorization_decimal=Decimal("0.002"),
            )
        )
        intent = await store.read_intent(intent_id)
        assert intent is not None
        request = submit_request(intent_id)
        child_id = await _insert_child(intent_id, request.idempotency_key)
        cid = e1_client_order_id(request.idempotency_key)
        send = asyncio.create_task(forwarder.submit(intent, request, child_id=child_id))
        try:
            await asyncio.wait_for(send_paused.wait(), timeout=5)
            service_now += timedelta(seconds=301)
            recover = asyncio.create_task(
                recovery.reconcile(client_order_id=cid, dry_run=False, confirm=True)
            )
            if recovery_wins:
                result = await asyncio.wait_for(recover, timeout=5)
                assert (
                    result["results"][0]["reason"]
                    == "absent_at_broker_and_no_symbol_trades"
                )
                resume.set()
                result = await send
                assert (
                    result.not_sent_reason == "lower_guard_refused"
                    and fake.post_count() == 0
                )
            else:
                done, _ = await asyncio.wait({recover}, timeout=0.15)
                assert not done
                resume.set()
                assert (await send).accepted and fake.post_count() == 1
                result = await recover
                assert result["results"][0]["reason"] == "order_still_open"
        finally:
            resume.set()
            await asyncio.gather(send, return_exceptions=True)
    finally:
        await limited_engine.dispose()


def _buy_plan_for_test(now, symbol, *, target=Decimal("52")):
    from app.services.level_plans.rules import Plan

    return Plan(
        market="binance",
        symbol=symbol,
        state="active",
        reason_code=None,
        # The table requires a non-empty list drawn from the closed vocabulary.
        rationale_codes=("swing_support",),
        quote_currency="USDT",
        buy_limit_price=Decimal("50"),
        buy_max_price=Decimal("51"),
        quantity=Decimal("1"),
        notional=Decimal("50"),
        sell_target_price=target,
        stop_price=Decimal("48"),
        invalidation_price=Decimal("47"),
        valid_until=now + timedelta(hours=1),
        budget=Decimal("60"),
        budget_source="default",
        data_cutoff=now,
        last_bar_at=now,
        mock_only=True,
        atr=Decimal("1"),
        support_price=Decimal("48"),
        resistance_price=target,
    )


@pytest.mark.parametrize(
    "scenario", ["zero", "partial", "target", "stop", "uncertain_zero"]
)
async def test_e1_ioc_entry_and_exit_over_signed_demo_http(
    monkeypatch, scenario, _roundtrip_strategy
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    import httpx

    from app.core.binance_demo_ids import e1_client_order_id
    from app.core.config import settings
    from app.core.price_grid import SpotGrid
    from app.execution_intent_gateway_server import create_app
    from app.models.level_plan import plans
    from app.services.brokers.binance import public_daily
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.brokers.binance.spot_demo import mcp_orders
    from app.services.execution_intent_gateway.binance_demo_forwarder import (
        default_service,
    )
    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )
    from app.services.level_plans.producer import MarketPlans, build_market
    from app.services.level_plans.store import insert_batch
    from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
        FakeBinance,
        build_client,
    )
    from tests.services.level_plans.test_held import _peak_bars

    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", "test-token")
    monkeypatch.setattr(
        settings, "EXECUTION_INTENT_GATEWAY_TOKEN_HEADER", "X-Test-Token"
    )
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED", "true")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    fake = FakeBinance(balances={"BTC": ("0", "0"), "USDT": ("100", "0")})
    at_post = []
    symbol = "BTCUSDT"
    quantity = Decimal("0.002")
    stop, target = Decimal("48000"), Decimal("52000")
    net = Decimal("0.001") if scenario == "stop" else Decimal("0.0009999")

    async def signed_handler(request):
        response = fake.handler(request)
        if request.method != "POST" or request.url.path != "/api/v3/order":
            return response
        params = request.url.params
        assert request.url.host == "demo-api.binance.com"
        assert params["signature"] and params["timeInForce"] == "IOC"
        assert params["type"] == "LIMIT"
        cid = params["newClientOrderId"]
        async with AsyncSessionLocal() as session:
            ledger = BinanceDemoLedgerService(session)
            row = await ledger.get_by_client_order_id(cid)
            assert row is not None
            assert row.lifecycle_state == "validated"
            assert row.extra_metadata["send_state"] == "sending"
            assert row.extra_metadata["operation_owner"] == "e1"
            at_post.append((params["side"], row.parent_client_order_id))
        if params["side"] == "BUY":
            if scenario not in {"zero", "uncertain_zero"}:
                fake.mark_filled(
                    cid,
                    qty="0.001",
                    price="50000",
                    commission_asset="USDT" if scenario == "stop" else "BTC",
                )
                fake.balances["BTC"] = (str(net), "0")
            fake.orders[cid]["status"] = "EXPIRED"
            if scenario == "uncertain_zero":
                raise httpx.ReadTimeout(
                    "test lost the IOC acknowledgement", request=request
                )
        else:
            fake.mark_filled(
                cid,
                qty="0.00098" if scenario == "target" else params["quantity"],
                price=params["price"],
                commission_asset="USDT",
            )
            if scenario == "target":
                fake.orders[cid]["status"] = "EXPIRED"
        return response

    def client():
        broker = build_client(monkeypatch, fake)
        broker._client._transport = httpx.MockTransport(signed_handler)
        return broker

    monkeypatch.setattr(mcp_orders, "default_client_factory", client)
    reads = SqlBinanceDemoReads(AsyncSessionLocal)
    account = await reads.account_ref()
    assert account is not None
    now = datetime.now(UTC)

    async def publish(batch):
        async with AsyncSessionLocal() as session:
            batch_id = await insert_batch(session, batch)
            plan_id, version = (
                await session.execute(
                    select(plans.c.id, plans.c.plan_version).where(
                        plans.c.batch_id == batch_id, plans.c.symbol == symbol
                    )
                )
            ).one()
            await session.commit()
        return plan_id, version

    buy = replace(
        _buy_plan_for_test(now, symbol, target=target),
        buy_limit_price=Decimal("50000"),
        buy_max_price=Decimal("50100"),
        stop_price=stop,
        invalidation_price=Decimal("47000"),
        quantity=quantity,
        notional=Decimal("100"),
        budget=Decimal("100"),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://gateway.test",
        headers={"X-Test-Token": "test-token"},
    ) as http:

        async def issue(plan_id, version, body):
            response = await http.post(
                f"/execution-intents/level-plans/{plan_id}/versions/{version}/intents",
                headers={"X-Execution-Intent-Confirm": f"lp:{plan_id}:{version}"},
                json=body,
            )
            assert response.status_code == 200, response.text
            (item,) = response.json()["intents"]
            assert item["status"] == "issued", item
            return item

        async def submit(item, *, status="accepted"):
            response = await http.post(
                "/execution-intents/children",
                headers={"X-Execution-Intent-Confirm": item["journal_key"]},
                json={
                    "action": "submit",
                    "intent_id": item["intent_id"],
                    "idempotency_key": item["journal_key"],
                    "quantity_decimal": item["max_quantity_decimal"],
                    "limit_price_usdt": item["order_price_usdt"],
                },
            )
            assert response.status_code == 200, response.text
            receipt = response.json()
            assert receipt["status"] == status, receipt
            return e1_client_order_id(item["journal_key"])

        entry_plan, entry_version = await publish(
            MarketPlans(
                "binance", now, now, now.date(), "test", {}, "absent", (), (buy,)
            )
        )
        entry = await issue(entry_plan, entry_version, {})
        assert Decimal(entry["max_quantity_decimal"]) == quantity
        assert (
            await reads.reserved_notional_e8(
                account, now=datetime.now(UTC), exclude=UUID(int=0)
            )
            == 100 * 10**8
        )
        root_id = await submit(
            entry, status="uncertain" if scenario == "uncertain_zero" else "accepted"
        )
        assert fake.post_count() == 1
        assert at_post == [("BUY", None)]
        if scenario == "uncertain_zero":
            async with AsyncSessionLocal() as session:
                assert await BinanceDemoLedgerService(session).has_e1_entry_exposure(
                    symbol
                )
            await default_service().reconcile(
                client_order_id=root_id, dry_run=False, confirm=True
            )
            async with AsyncSessionLocal() as session:
                ledger = BinanceDemoLedgerService(session)
                root = await ledger.get_by_client_order_id(root_id)
                assert root is not None and root.lifecycle_state == "cancelled"
                assert root.extra_metadata["cancel_evidence"]["executed_qty"] == "0"
                assert not await ledger.has_e1_entry_exposure(symbol)
            (child,) = await BinanceDemoStore(AsyncSessionLocal).read_children(
                UUID(entry["intent_id"])
            )
            assert child.state is ChildState.UNCERTAIN
            assert fake.post_count() == 1
            return
        assert (
            await reads.reserved_notional_e8(
                account, now=datetime.now(UTC), exclude=UUID(int=0)
            )
            == 0
        )
        async with AsyncSessionLocal() as session:
            ledger = BinanceDemoLedgerService(session)
            root = await ledger.get_by_client_order_id(root_id)
            assert root is not None and root.broker_order_id is not None
            open_root = await ledger.has_open_lifecycle_for_instrument(
                product="spot", instrument_id=root.instrument_id
            )
            position = await ledger.e1_position(
                symbol=symbol, account_ref=account, root_id=root_id
            )
            assert await ledger.has_e1_entry_exposure(symbol) is (scenario != "zero")
            if scenario == "zero":
                assert root.lifecycle_state == "cancelled" and not open_root
                assert root.extra_metadata["cancel_evidence"]["executed_qty"] == "0"
                assert position is None
                return
            assert root.lifecycle_state == "filled" and open_root
            assert position is not None and position.available == net
            assert not position.unresolved and position.exit_plan_id == entry_plan
            assert (
                root.extra_metadata["fill_evidence"]["source"] == "order_query+myTrades"
            )
        if scenario == "partial":
            return

        published = datetime.now(UTC)
        klines = tuple(
            public_daily.DailyKline(
                open_time=bar.time - timedelta(days=1),
                close_time=bar.time,
                open=bar.open * 5,
                high=bar.high * 5,
                low=bar.low * 5,
                close=bar.close * 5,
                volume=bar.volume or Decimal(0),
            )
            for bar in _peak_bars(published)
        )
        monkeypatch.setattr(
            public_daily, "fetch_usdt_spot_candidates", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(
            public_daily,
            "fetch_daily_klines",
            AsyncMock(
                side_effect=lambda _symbols: ({symbol: klines}, datetime.now(UTC), {})
            ),
        )
        monkeypatch.setattr(
            public_daily,
            "fetch_spot_grids",
            AsyncMock(
                return_value={
                    symbol: SpotGrid(
                        Decimal("0.01"),
                        Decimal("0.01"),
                        Decimal("0.00001"),
                        Decimal("0.00001"),
                    )
                }
            ),
        )
        async with AsyncSessionLocal() as session:
            batch = await build_market(session, "binance", top_n=1, now=published)
        (reduce,) = (row for row in batch.plans if row.symbol == symbol)
        assert reduce.symbol == symbol and reduce.state == "active", reduce
        assert reduce.v2 is not None and reduce.v2.side == "reduce"
        assert "binance_demo_e1_position" in batch.inputs[symbol]["candidate_sources"]
        exit_plan, exit_version = await publish(batch)
        bid = str(
            reduce.sell_target_price if scenario == "target" else reduce.stop_price
        )
        exit_intent = await issue(
            exit_plan,
            exit_version,
            {
                "delivery": "trigger",
                "legs": [
                    {
                        "leg": scenario,
                        "quote": {
                            "session": "crypto_24h",
                            "venue": "BINANCE",
                            "observed_at": datetime.now(UTC).isoformat(),
                            "best_bid": bid,
                            "bid_depth": str(quantity),
                        },
                    }
                ],
            },
        )
        assert Decimal(exit_intent["order_price_usdt"]) == Decimal(bid)
        assert Decimal(exit_intent["max_quantity_decimal"]) == (
            Decimal("0.00099") if scenario == "target" else net
        )
        exit_id = await submit(exit_intent)
        assert fake.post_count() == 2
        assert at_post == [("BUY", None), ("SELL", root_id)]
        async with AsyncSessionLocal() as session:
            ledger = BinanceDemoLedgerService(session)
            exit_order = await ledger.get_by_client_order_id(exit_id)
            assert exit_order is not None and exit_order.lifecycle_state == "filled"
            root = await ledger.get_by_client_order_id(root_id)
            assert root is not None and root.lifecycle_state == "closed"
            assert not await ledger.has_open_lifecycle_for_instrument(
                product="spot", instrument_id=root.instrument_id
            )
            assert not await ledger.has_e1_entry_exposure(symbol)
            if scenario == "target":
                assert Decimal(root.extra_metadata["unsellable_base_dust"]) == Decimal(
                    "0.0000199"
                )
                assert (
                    root.extra_metadata["dust_price_basis"] == "entry_plan_exit_ceiling"
                )
                assert root.extra_metadata["dust_exit_plan_id"] == entry_plan
                assert Decimal(root.extra_metadata["dust_price_ceiling"]) == target
            else:
                assert "unsellable_base_dust" not in root.extra_metadata


async def test_current_batch_accepts_the_same_execution_version_and_rejects_removal():
    from dataclasses import replace

    from app.services.execution_intent_gateway.binance_demo_store import plan_is_current
    from app.services.level_plans.producer import MarketPlans
    from app.services.level_plans.store import insert_batch

    now = datetime.now(UTC)
    symbol = "TEST" + uuid4().hex[:6].upper() + "USDT"
    plan = _buy_plan_for_test(now, symbol)
    batch = MarketPlans(
        "binance", now, now, now.date(), "test", {}, "absent", (), (plan,)
    )
    async with AsyncSessionLocal() as session:
        first = await insert_batch(session, batch)
        same = await insert_batch(
            session, replace(batch, observed_at=now + timedelta(seconds=1))
        )
        assert same != first and await plan_is_current(session, symbol, 1, "buy")
        assert not await plan_is_current(session, symbol, 2, "buy")
        assert not await plan_is_current(session, symbol, 1, "reduce")
        await insert_batch(
            session, replace(batch, observed_at=now + timedelta(seconds=2), plans=())
        )
        assert not await plan_is_current(session, symbol, 1, "buy")
        await session.rollback()


@pytest.mark.parametrize(
    ("acquired", "sold", "expected"),
    [
        ("0.00000999", None, None),
        ("0.002", "0.00198", None),
        ("0.002", "0.00180", "close_legs_smaller_than_position"),
    ],
)
async def test_e1_root_settlement_records_only_proven_lot_or_notional_dust(
    acquired, sold, expected
):
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    buy = uuid4()
    buy_key = "lps:" + "a" * 32
    await _insert_intent(_values(buy))
    await _accepted_child(buy, buy_key)
    parent = await _ledger_row(buy_key, side="BUY", filled=acquired)
    if sold:
        sell = uuid4()
        key = "lps:" + "b" * 32
        await _insert_intent(
            _values(
                sell,
                level_plan_id=10,
                side="sell",
                level_plan_side="reduce",
                level_plan_leg="target",
                level_plan_delivery="trigger",
                invalidation_price_krw=None,
                authorization_ref=f"level-plan:9:4:root:{parent}",
                position_at_authorization_decimal=Decimal("0.002"),
            )
        )
        await _accepted_child(sell, key)
        await _ledger_row(
            key, side="SELL", broker_id="2", filled=sold, parent_client_order_id=parent
        )
    async with AsyncSessionLocal() as session:
        ledger = BinanceDemoLedgerService(session)
        reason = await ledger.settle_owned_root(
            parent,
            symbol="BTCUSDT",
            fingerprint=FINGERPRINT,
            now=datetime.now(UTC),
            step_size=Decimal("0.00001"),
            min_qty=Decimal("0.00001"),
            max_price=Decimal("52000"),
            min_price=Decimal("0.01"),
            tick_size=Decimal("0.01"),
            min_notional=Decimal("5"),
        )
        assert reason == expected
        row = await ledger.get_by_client_order_id(parent)
        if expected is None:
            assert row.lifecycle_state == "closed"
            assert Decimal(row.extra_metadata["unsellable_base_dust"]) == (
                Decimal(acquired) - Decimal(sold or 0)
            )
        else:
            assert row.lifecycle_state == "filled"
        await session.commit()


@pytest.mark.parametrize("filled", [None, "0.002"], ids=["open", "filled"])
async def test_manual_root_blocks_e1_and_contributes_no_proven_quantity(filled):
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )

    intent_id = uuid4()
    key = "lps:" + "8" * 32
    await _insert_intent(_values(intent_id))
    await _ledger_row(key, side="BUY", filled=filled, e1_claim=False)
    try:
        reads = SqlBinanceDemoReads(AsyncSessionLocal)
        assert await reads.symbol_has_manual_root("BTCUSDT")
        assert await reads.proven_net_quantity("BTCUSDT", ACCOUNT_REF) == Decimal(0)
        async with AsyncSessionLocal() as session:
            assert (
                "BTCUSDT"
                not in await BinanceDemoLedgerService(session).open_e1_spot_positions()
            )
    finally:
        await _insert_child(intent_id, key)


@pytest.mark.parametrize(
    ("executed", "expected_state"),
    [("0.001", "filled"), ("0.00001", "closed")],
    ids=["sellable-residual", "sub-lot-dust"],
)
async def test_partial_buy_cancel_projects_verified_inventory(
    monkeypatch,
    executed,
    expected_state,
):
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.brokers.binance.spot_demo.mcp_orders import SpotDemoOrderService
    from app.services.execution_intent_gateway.binance_demo_forwarder import (
        default_ledger_scope,
    )
    from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
        FakeBinance,
        build_client,
    )

    fake = FakeBinance()

    def client():
        return build_client(monkeypatch, fake)

    probe = client()
    fingerprint = probe.credential_fingerprint
    await probe.aclose()
    account = f"binance_spot_demo:{fingerprint}"
    intent_id = uuid4()
    key = "lps:" + "a" * 32
    await _insert_intent(_values(intent_id, plan_account_ref=account))
    await _accepted_child(intent_id, key)
    cid = await _ledger_row(key, side="BUY", broker_id=None, fingerprint=fingerprint)

    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "clientOrderId": cid,
        "orderId": 1,
        "side": "BUY",
        "origQty": "0.002",
    }
    fake.mark_filled(cid, qty=executed, price="50000")
    fake.orders[cid]["status"] = "PARTIALLY_FILLED"
    service = SpotDemoOrderService(
        client_factory=client, ledger_scope_factory=default_ledger_scope
    )
    receipt = await service.cancel(client_order_id=cid, confirm=True)
    assert receipt["cancelled"] and receipt["evidence"]["applied"]

    expected = Decimal(executed) - Decimal("0.0000001")
    async with AsyncSessionLocal() as session:
        ledger = BinanceDemoLedgerService(session)
        row = await ledger.get_by_client_order_id(cid)
        assert row is not None
        assert (
            row.extra_metadata["fill_evidence"]["source"] == "cancel_receipt+myTrades"
        )
        assert row.lifecycle_state == expected_state
        position = await ledger.e1_position(
            symbol="BTCUSDT", account_ref=account, root_id=cid
        )
        residuals = await ledger.open_e1_spot_positions()
        if expected_state == "filled":
            assert residuals["BTCUSDT"].residual == expected
            assert position is not None and position.available == expected
        else:
            assert "BTCUSDT" not in residuals
            assert position is None
            assert Decimal(row.extra_metadata["unsellable_base_dust"]) == expected


async def test_exit_ceiling_uses_bound_entry_plan_after_republication() -> None:
    from app.core.binance_demo_ids import e1_client_order_id
    from app.models.level_plan import plans
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.level_plans.producer import MarketPlans
    from app.services.level_plans.store import insert_batch

    now = datetime.now(UTC)
    symbol = "TEST" + uuid4().hex[:6].upper() + "USDT"
    key = "lps:" + "d" * 32
    cid = e1_client_order_id(key)
    intent_id = uuid4()
    async with AsyncSessionLocal() as session:
        plan = _buy_plan_for_test(now, symbol, target=Decimal("52000"))
        batch_id = await insert_batch(
            session,
            MarketPlans(
                "binance", now, now, now.date(), "test", {}, "absent", (), (plan,)
            ),
        )
        plan_id, version = (
            await session.execute(
                select(plans.c.id, plans.c.plan_version).where(
                    plans.c.batch_id == batch_id
                )
            )
        ).one()
        await session.execute(
            insert(ExecutionIntent).values(
                **_values(
                    intent_id,
                    symbol=symbol,
                    level_plan_id=plan_id,
                    level_plan_batch_id=batch_id,
                    plan_version=version,
                )
            )
        )
        session.add(
            ExecutionChildRequest(
                intent_id=intent_id,
                idempotency_key=key,
                request_digest="r" * 64,
                action="submit",
                quantity_decimal=Decimal("0.002"),
                limit_price_krw=50_000 * 10**8,
                state="sending",
            )
        )
        await session.flush()
        ledger = BinanceDemoLedgerService(session)
        instrument = await ledger.resolve_or_create_instrument(
            venue="binance",
            product="spot",
            venue_symbol=symbol,
            base_asset=symbol.removesuffix("USDT"),
            quote_asset="USDT",
        )
        await ledger.record_planned(
            instrument_id=instrument,
            product="spot",
            venue_host="demo-api.binance.com",
            client_order_id=cid,
            side="BUY",
            order_type="LIMIT",
            qty=Decimal("0.002"),
            price=Decimal("50000"),
            now=now,
            extra_metadata={
                "source": "hk8701-binance-demo-mcp",
                "e1_claim": True,
                "credential_fingerprint": FINGERPRINT,
            },
        )
        await ledger.record_previewed(client_order_id=cid, now=now)
        await ledger.record_validated(client_order_id=cid, now=now)
        await ledger.record_submitted(client_order_id=cid, broker_order_id="1", now=now)
        await ledger.record_filled(
            client_order_id=cid,
            now=now,
            extra_metadata_merge={
                "base_net_quantity": "0.00002",
                "filled_qty": "0.00002",
                "fill_evidence": {"source": "order_query+myTrades"},
            },
        )
        newer = now + timedelta(seconds=1)
        await insert_batch(
            session,
            MarketPlans(
                "binance",
                newer,
                newer,
                now.date(),
                "test",
                {},
                "absent",
                (),
                (_buy_plan_for_test(newer, symbol, target=Decimal("500000")),),
            ),
        )
        position = await ledger.e1_position(
            symbol=symbol, account_ref=ACCOUNT_REF, root_id=cid
        )
        assert position is not None
        assert position.exit_price_ceiling == Decimal("52000")
        assert position.exit_plan_id == plan_id
        result = await ledger.settle_owned_root(
            cid,
            symbol=symbol,
            fingerprint=FINGERPRINT,
            now=newer,
            step_size=Decimal("0.00001"),
            min_qty=Decimal("0.00001"),
            min_notional=Decimal("5"),
            max_price=Decimal("1000000"),
            min_price=Decimal("0.01"),
            tick_size=Decimal("0.01"),
        )
        assert result is None
        row = await ledger.get_by_client_order_id(cid)
        assert row.lifecycle_state == "closed"
        assert row.extra_metadata["dust_exit_plan_id"] == plan_id
        await session.rollback()

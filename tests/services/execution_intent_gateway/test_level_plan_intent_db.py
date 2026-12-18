"""hk 8004 — level plan intents against the run-owned test database (runs in CI).

Proves what the memory tests cannot: the real SQL plan source reads a plan row the
producer wrote, the v3 CHECK admits a level plan binding and refuses a mixed one,
the SQL guard refuses a superseded version at reservation, and the SQL evidence
reader and ``other_intents`` read an earlier order's journal before it is cancelled.

``public.level_plans`` is insert-only, so every test uses a fresh symbol.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, text
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
from app.models.execution_intent import ExecutionIntent
from app.models.review import KISMockOrderLedger
from app.schemas.execution_intent import CancelChild
from app.services.execution_intent_gateway.gateway import IntentGateway
from app.services.execution_intent_gateway.kis_mock_forwarder import (
    order_correlation_id,
)
from app.services.execution_intent_gateway.level_plan_funding import (
    CashRead,
    Funding,
)
from app.services.execution_intent_gateway.level_plan_funding_io import (
    SqlAccountLock,
    SqlFundingRecorder,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    LevelPlanRefused,
    cancel_key,
    issue_level_plan_intent,
    trigger_child,
)
from app.services.execution_intent_gateway.level_plan_source import SqlLevelPlanSource
from app.services.execution_intent_gateway.plan_binding import SqlPlanGuard
from app.services.execution_intent_gateway.query import SqlLedgerEvidenceReader
from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore
from app.services.level_plans import rules, trigger_rules
from app.services.level_plans import store as level_store
from app.services.level_plans import v2 as level_v2
from app.services.level_plans.producer import MarketPlans
from tests._run_owned_database import validate_run_owned_database_url
from tests._scoring_tables_lock import scoring_tables_lock
from tests.services.execution_intent_gateway.support import (
    ENABLED,
    FakeBroker,
    FakeKillSwitch,
    journal_tables_lock,
)

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ACCOUNT = "acct_" + "b" * 32
RUN_ID = uuid4()


@pytest_asyncio.fixture(autouse=True)
async def _cleanup() -> Any:
    async with scoring_tables_lock(), journal_tables_lock():
        yield
        async with AsyncSessionLocal() as session:
            await session.execute(
                text(
                    "TRUNCATE review.execution_child_requests, review.execution_intents"
                )
            )
            await session.execute(
                text("DROP TABLE IF EXISTS review.candidate_scoring_runs")
            )
            await session.execute(
                text(
                    "DROP FUNCTION IF EXISTS review.reject_candidate_scoring_mutation()"
                )
            )
            await session.commit()


def _symbol() -> str:
    """A KRX-shaped symbol (digit first) no earlier run used."""
    return "9" + uuid4().hex[:5].upper()


def _now() -> datetime:
    return datetime.now(UTC)


class FreshCash:
    """A broker with plenty of orderable cash, read at the moment it is asked."""

    krw = 10_000_000_000

    async def read(self) -> CashRead:
        return CashRead(orderable_krw=self.krw, read_at=datetime.now(UTC))


def _close(_day: Any) -> tuple[str, datetime]:
    """The DB trigger bounds an intent to 24 hours of the real clock."""
    return "open", _now() + timedelta(hours=2)


def _plan(symbol: str, now: datetime, *, quantity: str = "150") -> rules.Plan:
    return rules.Plan(
        market="kr",
        symbol=symbol,
        state="active",
        reason_code=None,
        rationale_codes=("swing_support", "atr_stop"),
        quote_currency="KRW",
        buy_limit_price=Decimal("10000"),
        buy_max_price=Decimal("10200"),
        quantity=Decimal(quantity),
        notional=Decimal(quantity) * Decimal("10000"),
        sell_target_price=Decimal("10900"),
        stop_price=Decimal("9500"),
        invalidation_price=Decimal("9400"),
        valid_until=now + timedelta(days=3),
        budget=Decimal("1500000"),
        budget_source="default",
        data_cutoff=now - timedelta(hours=1),
        last_bar_at=now - timedelta(days=1),
        mock_only=True,
        atr=Decimal("200"),
        support_price=Decimal("9800"),
        resistance_price=Decimal("10800"),
    )


async def _publish(symbol: str, *, now: datetime, quantity: str = "150") -> int:
    """The producer stores one more batch of the symbol; the newest row's id.

    The same ``now`` and ``quantity`` restate the plan (the version is kept, hk
    8003); a different quantity changes what the order does, so the version advances.
    """
    batch = MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now - timedelta(minutes=5),
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20, "scoring_run_id": str(RUN_ID)},
        watchlist_state="absent",
        warnings=(),
        plans=(_plan(symbol, now, quantity=quantity),),
        inputs={symbol: {"bars": {"count": 40}}},
    )
    async with AsyncSessionLocal() as session:
        await _store_run(session)
        await level_store.insert_batch(session, batch)
        await session.commit()
        return int(
            (
                await session.execute(
                    text(
                        "SELECT id FROM public.level_plans WHERE symbol = :symbol "
                        "ORDER BY plan_version DESC, id DESC LIMIT 1"
                    ),
                    {"symbol": symbol},
                )
            ).scalar_one()
        )


async def _store_run(session: Any) -> None:
    """hk 9129: issuance verifies the batch's run is a stored scoring run.

    The scoring table is migration-owned; install it when the test schema lacks it.
    """
    present = await session.scalar(
        text("SELECT to_regclass('review.candidate_scoring_runs') IS NOT NULL")
    )
    if not present:
        from tests.services.candidate_scoring.test_runs_db import _migrate

        connection = await session.connection()
        await connection.run_sync(_migrate)
    await session.execute(
        text(
            "INSERT INTO review.candidate_scoring_runs "
            "(id, market, venue, session, cutoff_at, payload) "
            "VALUES (:id, 'kr', 'KRX', 'closed', now(), '{}'::jsonb) "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"id": RUN_ID},
    )


class Rig:
    def __init__(self) -> None:
        self.guard = SqlPlanGuard(AsyncSessionLocal)
        self.store = SqlAlchemyGatewayStore(AsyncSessionLocal, plan_guard=self.guard)
        self.source = SqlLevelPlanSource(AsyncSessionLocal)
        self.evidence = SqlLedgerEvidenceReader(AsyncSessionLocal)
        self.broker = FakeBroker()
        self.cash = FreshCash()
        self.funding = Funding(
            cash=self.cash,
            lock=SqlAccountLock(),
            recorder=SqlFundingRecorder(AsyncSessionLocal),
        )
        self.gateway = IntentGateway(
            store=self.store,
            forwarders={"kis_mock": self.broker},  # type: ignore[dict-item]
            kill_switch=FakeKillSwitch(),
            environment=ENABLED,
            plan_guard=self.guard,
        )

    async def issue(self, plan_id: int) -> Any:
        async def cancel(child: CancelChild) -> Any:
            return await self.gateway.handle(child, confirm=True)

        return await issue_level_plan_intent(
            self.source,
            self.evidence,
            self.store,
            request=IssueRequest(plan_id=plan_id, position=0, account_ref=ACCOUNT),
            now=_now(),
            funding=self.funding,
            cancel=cancel,
            session_close=_close,
        )

    def places(self) -> int:
        return len([c for c in self.broker.calls if c[0] == "submit"])

    def cancels(self) -> int:
        return len([c for c in self.broker.calls if c[0] == "cancel"])


async def _intent_row(intent_id: UUID) -> Any:
    async with AsyncSessionLocal() as session:
        return (
            (
                await session.execute(
                    text(
                        "SELECT schema_version, level_plan_id, level_plan_batch_id, "
                        "scoring_run_id, level_plan_side, plan_version, "
                        "plan_account_ref, plan_venue, plan_session, "
                        "plan_head_id, plan_row_key, plan_action, "
                        "invalidation_price_krw, max_quantity, side, "
                        "limit_price_krw, max_notional_krw, max_slippage_bps, "
                        "position_at_authorization, min_position_after, "
                        "max_position_after, level_plan_leg, level_plan_delivery "
                        "FROM review.execution_intents WHERE id = :id"
                    ),
                    {"id": intent_id},
                )
            )
            .mappings()
            .one()
        )


async def test_a_stored_plan_version_is_issued_and_its_binding_round_trips() -> None:
    rig = Rig()
    symbol = _symbol()
    plan_id = await _publish(symbol, now=_now())

    issued = await rig.issue(plan_id)
    assert issued.created is True

    row = await _intent_row(issued.intent_id)
    assert row["schema_version"] == 3
    assert row["level_plan_id"] == plan_id
    assert row["scoring_run_id"] == RUN_ID
    assert row["level_plan_side"] == "buy"
    assert row["plan_version"] == 1
    assert (row["plan_account_ref"], row["plan_venue"]) == (ACCOUNT, "KRX")
    assert row["plan_session"] == "krx_regular"
    assert row["plan_head_id"] is None and row["plan_row_key"] is None
    assert row["plan_action"] is None
    assert row["invalidation_price_krw"] == 9_400 and row["max_quantity"] == 150
    async with AsyncSessionLocal() as session:
        batch = (
            await session.execute(
                text("SELECT batch_id FROM public.level_plans WHERE id = :id"),
                {"id": plan_id},
            )
        ).scalar_one()
    assert row["level_plan_batch_id"] == batch

    again = await rig.issue(plan_id)  # the same trigger redelivered
    assert again.created is False and again.intent_id == issued.intent_id


async def test_a_restated_plan_keeps_its_version_and_is_the_same_intent() -> None:
    """hk 8003: a batch that restates the plan stores a new row with the same
    version. A trigger through either row is one intent, one order."""
    rig = Rig()
    symbol = _symbol()
    now = _now()
    first = await _publish(symbol, now=now)
    issued = await rig.issue(first)
    sent = await rig.gateway.handle(trigger_child(issued.snapshot), confirm=True)
    assert sent.status == "accepted"

    second = await _publish(symbol, now=now)  # the same plan again
    assert second != first
    again = await rig.issue(second)

    assert again.created is False and again.intent_id == issued.intent_id
    row = await _intent_row(issued.intent_id)
    assert row["level_plan_id"] == first and row["plan_version"] == 1
    replay = await rig.gateway.handle(trigger_child(again.snapshot), confirm=True)
    assert replay.replayed is True
    assert rig.places() == 1 and rig.cancels() == 0


async def test_a_superseded_version_issues_nothing_and_cannot_send() -> None:
    rig = Rig()
    symbol = _symbol()
    first = await _publish(symbol, now=_now())
    old = await rig.issue(first)
    second = await _publish(symbol, now=_now(), quantity="160")

    with pytest.raises(LevelPlanRefused) as refused:
        await rig.issue(first)
    assert refused.value.code == "plan_version_stale"

    # The intent issued before the newer version arrived is refused by the SQL guard.
    stale = await rig.gateway.handle(trigger_child(old.snapshot), confirm=True)
    assert (stale.status, stale.reason) == ("refused", "plan_version_stale")
    assert rig.broker.calls == []

    new = await rig.issue(second)
    child = trigger_child(new.snapshot)
    sent = await rig.gateway.handle(child, confirm=True)
    replay = await rig.gateway.handle(child, confirm=True)
    assert sent.status == "accepted" and replay.replayed is True
    assert rig.places() == 1


def _ledger_row(symbol: str, order_no: str, root_key: str) -> KISMockOrderLedger:
    """The broker-accepted order's ``kis_mock_order_ledger`` row, as the gateway's
    own submit writes it (the correlation id names the journal root)."""
    return KISMockOrderLedger(
        trade_date=_now(),
        symbol=symbol,
        instrument_type="equity_kr",
        side="buy",
        order_type="limit",
        quantity=Decimal("150"),
        price=Decimal("10000"),
        amount=Decimal("1500000"),
        currency="KRW",
        order_no=order_no,
        account_mode="kis_mock",
        broker="kis",
        status="accepted",
        lifecycle_state="accepted",
        correlation_id=order_correlation_id(root_key),
    )


async def test_an_order_the_ledger_has_not_recorded_is_not_cancelled() -> None:
    """The real forwarder refuses a follow-up cancel with no ledger row, and the
    gateway journals that as uncertain under a key that can never be sent again."""
    rig = Rig()
    symbol = _symbol()
    first = await _publish(symbol, now=_now())
    old = await rig.issue(first)
    old_child = trigger_child(old.snapshot)
    assert (await rig.gateway.handle(old_child, confirm=True)).status == "accepted"
    second = await _publish(symbol, now=_now(), quantity="160")

    with pytest.raises(LevelPlanRefused) as refused:
        await rig.issue(second)
    assert refused.value.code == "prior_order_status_unknown"
    assert [item["reason"] for item in refused.value.detail["blocked"]] == [
        "ledger_row_missing"
    ]
    assert rig.cancels() == 0


async def test_a_working_order_is_read_cancelled_once_and_blocks_the_next_version() -> (
    None
):
    rig = Rig()
    symbol = _symbol()
    first = await _publish(symbol, now=_now())
    old = await rig.issue(first)
    old_child = trigger_child(old.snapshot)
    sent = await rig.gateway.handle(old_child, confirm=True)
    assert sent.status == "accepted" and sent.broker_order_id is not None
    async with AsyncSessionLocal() as session:
        row = _ledger_row(symbol, sent.broker_order_id, old_child.idempotency_key)
        session.add(row)
        await session.commit()
        ledger_id = row.id
    second = await _publish(symbol, now=_now(), quantity="160")

    try:
        with pytest.raises(LevelPlanRefused) as working:
            await rig.issue(second)
        assert working.value.code == "prior_order_working"
        assert rig.cancels() == 1

        # The journal's accepted cancel does not settle the order: only the ledger does.
        with pytest.raises(LevelPlanRefused) as unsettled:
            await rig.issue(second)
        assert unsettled.value.code == "prior_intent_unsettled"
        assert rig.cancels() == 1

        replay = await rig.gateway.handle(
            CancelChild(
                action="cancel",
                intent_id=old.intent_id,
                idempotency_key=cancel_key(old.intent_id, old_child.idempotency_key),
                target_idempotency_key=old_child.idempotency_key,
            ),
            confirm=True,
        )
        assert replay.replayed is True and rig.cancels() == 1

        # The broker confirmed the cancel and the ledger says so: now it is settled.
        # (The same ORM delete and insert ``test_query_db.py`` uses to seed rows.)
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(KISMockOrderLedger).where(KISMockOrderLedger.id == ledger_id)
            )
            settled = _ledger_row(
                symbol, sent.broker_order_id, old_child.idempotency_key
            )
            # A cancelled order keeps status 'accepted' (the column allows only
            # accepted/rejected/unknown); the cancel is in the lifecycle state.
            settled.lifecycle_state = "cancelled"
            settled.last_reconcile_detail = {"broker_cancel_confirmed": True}
            session.add(settled)
            await session.commit()
        issued = await rig.issue(second)
        assert issued.created is True and issued.prior_filled_quantity == 0
        assert rig.cancels() == 1
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(KISMockOrderLedger).where(KISMockOrderLedger.symbol == symbol)
            )
            await session.commit()


def _values(intent_id: UUID, **overrides: Any) -> dict[str, Any]:
    now = _now()
    values: dict[str, Any] = {
        "id": intent_id,
        "schema_version": 3,
        "strategy": "level_plan.level-plan-v1",
        "account": "kis_mock",
        "venue": "krx",
        "symbol": _symbol(),
        "side": "buy",
        "max_quantity": 10,
        "max_notional_krw": 100_000,
        "limit_price_krw": 10_000,
        "max_slippage_bps": 0,
        "position_at_authorization": 0,
        "min_position_after": 0,
        "max_position_after": 10,
        "policy_version": "level-plan-v1",
        "authorization_ref": "level-plan:test",
        "expires_at": now + timedelta(hours=1),
        "intent_digest": "d",
        "plan_version": 1,
        "plan_account_ref": ACCOUNT,
        "plan_venue": "KRX",
        "plan_session": "krx_regular",
        "invalidation_price_krw": 9_400,
        "level_plan_id": 1,
        "level_plan_batch_id": 1,
        "scoring_run_id": RUN_ID,
        "level_plan_side": "buy",
    }
    values.update(overrides)
    return values


async def _insert(values: dict[str, Any]) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(insert(ExecutionIntent).values(**values))
        await session.commit()


async def test_the_check_admits_a_level_plan_binding_and_refuses_a_mixed_one() -> None:
    await _insert(_values(uuid4()))

    mixed: dict[str, Any] = {
        "plan_head_id": uuid4(),
        "plan_row_key": '["candidate","kr","123456",null]',
        "plan_action": "new",
    }
    for override in (
        mixed,
        {"plan_head_id": uuid4()},
        {"scoring_run_id": None},
        {"level_plan_side": "reduce"},
        {"side": "sell"},
        {"invalidation_price_krw": None},
        {"invalidation_price_krw": 10_000},
    ):
        with pytest.raises(DBAPIError):
            await _insert(_values(uuid4(), **override))


async def test_a_v1_row_cannot_carry_a_level_plan_column() -> None:
    v1 = {
        "id": uuid4(),
        "schema_version": 1,
        "strategy": "level_plan.level-plan-v1",
        "account": "kis_mock",
        "venue": "krx",
        "symbol": _symbol(),
        "side": "buy",
        "max_quantity": 10,
        "max_notional_krw": 100_000,
        "limit_price_krw": 10_000,
        "max_slippage_bps": 0,
        "position_at_authorization": 0,
        "min_position_after": 0,
        "max_position_after": 10,
        "policy_version": "p",
        "authorization_ref": "a",
        "expires_at": _now() + timedelta(hours=1),
        "intent_digest": "d",
    }
    await _insert(v1)
    with pytest.raises(DBAPIError):
        await _insert({**v1, "id": uuid4(), "level_plan_id": 7})


# --- a reduce version (hk 8063) ------------------------------------------------------------


def _reduce_plan(symbol: str, now: datetime, *, quantity: str = "100") -> rules.Plan:
    """A held symbol's reduce row as the producer writes it (hk 8024): target 10,900,
    stop 9,700, 100 of the 120 held planned."""
    fields = level_v2.derive_reduce(
        market="kr",
        target=Decimal("10900"),
        stop=Decimal("9700"),
        quantity=Decimal(quantity),
        held_quantity=Decimal("120"),
        mock_only=True,
        cutoff_at=now - timedelta(minutes=5),
    )
    return rules.Plan(
        market="kr",
        symbol=symbol,
        state="active",
        reason_code=None,
        rationale_codes=("held_reduce",),
        quote_currency="KRW",
        buy_limit_price=None,
        buy_max_price=None,
        quantity=Decimal(quantity),
        notional=Decimal(quantity) * Decimal("10900"),
        sell_target_price=Decimal("10900"),
        stop_price=Decimal("9700"),
        invalidation_price=Decimal("9600"),
        valid_until=now + timedelta(days=3),
        budget=Decimal("1500000"),
        budget_source="default",
        data_cutoff=now - timedelta(hours=1),
        last_bar_at=now - timedelta(days=1),
        mock_only=True,
        atr=Decimal("200"),
        support_price=Decimal("9800"),
        resistance_price=Decimal("10900"),
        v2=fields,
    )


async def _publish_reduce(symbol: str, *, now: datetime) -> int:
    batch = MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now - timedelta(minutes=5),
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20, "scoring_run_id": str(RUN_ID)},
        watchlist_state="absent",
        warnings=(),
        plans=(_reduce_plan(symbol, now),),
        inputs={symbol: {"bars": {"count": 40}}},
    )
    async with AsyncSessionLocal() as session:
        await _store_run(session)
        await level_store.insert_batch(session, batch)
        await session.commit()
        return int(
            (
                await session.execute(
                    text(
                        "SELECT id FROM public.level_plans WHERE symbol = :symbol "
                        "ORDER BY plan_version DESC, id DESC LIMIT 1"
                    ),
                    {"symbol": symbol},
                )
            ).scalar_one()
        )


async def _issue_reduce(
    rig: Rig,
    plan_id: int,
    *,
    delivery: str = "pre_submit",
    leg: str = "target",
    quote: Any = None,
    sellable: int = 100,
) -> Any:
    async def cancel(child: CancelChild) -> Any:
        return await rig.gateway.handle(child, confirm=True)

    now = _now()
    return await issue_level_plan_intent(
        rig.source,
        rig.evidence,
        rig.store,
        request=IssueRequest(
            plan_id=plan_id,
            position=120,
            account_ref=ACCOUNT,
            delivery=delivery,
            leg=leg,
            sellable=sellable,
            quote=quote,
        ),
        now=now,
        funding=rig.funding,
        cancel=cancel,
        session_close=_close,
        session_open=lambda _day: now - timedelta(hours=1),
    )


async def test_the_sql_source_reads_the_reduce_row_and_its_binding_round_trips() -> (
    None
):
    rig = Rig()
    symbol = _symbol()
    plan_id = await _publish_reduce(symbol, now=_now())

    row = await rig.source.plan(plan_id)
    assert row is not None and row.side == "reduce"
    assert (row.stop_price, row.sell_target_price) == (
        Decimal("9700"),
        Decimal("10900"),
    )
    assert row.price_params == {"stop_price": "9700", "max_slippage_bps": "100"}
    assert row.price_lower == Decimal("9610") and row.price_upper == Decimal("10900")

    issued = await _issue_reduce(rig, plan_id)
    assert issued.created is True and issued.order_price == 10_900
    stored = await _intent_row(issued.intent_id)
    assert stored["schema_version"] == 3 and stored["side"] == "sell"
    assert stored["level_plan_id"] == plan_id and stored["scoring_run_id"] == RUN_ID
    assert stored["level_plan_side"] == "reduce"
    assert (stored["level_plan_leg"], stored["level_plan_delivery"]) == (
        "target",
        "pre_submit",
    )
    assert stored["invalidation_price_krw"] is None and stored["max_slippage_bps"] == 0
    assert (stored["limit_price_krw"], stored["max_quantity"]) == (10_900, 100)
    assert stored["max_notional_krw"] == 1_090_000
    assert (
        stored["position_at_authorization"],
        stored["min_position_after"],
        stored["max_position_after"],
    ) == (120, 20, 120)
    assert stored["plan_head_id"] is None and stored["plan_action"] is None

    # A duplicate trigger is the same intent, and the gateway sends once.
    again = await _issue_reduce(rig, plan_id)
    assert again.created is False and again.intent_id == issued.intent_id
    child = trigger_child(again.snapshot)
    sent = await rig.gateway.handle(child, confirm=True)
    replay = await rig.gateway.handle(child, confirm=True)
    assert sent.status == "accepted" and replay.replayed is True
    assert rig.places() == 1


async def test_a_version_delivered_one_way_refuses_the_other_in_sql() -> None:
    rig = Rig()
    symbol = _symbol()
    plan_id = await _publish_reduce(symbol, now=_now())
    await _issue_reduce(rig, plan_id, delivery="pre_submit", leg="target")
    quote = trigger_rules.Quote(
        session="krx_regular",
        venue="KRX",
        observed_at=_now(),
        best_bid=Decimal("10900"),
        bid_depth=Decimal("100"),
    )
    with pytest.raises(LevelPlanRefused) as refused:
        await _issue_reduce(rig, plan_id, delivery="trigger", leg="target", quote=quote)
    assert refused.value.code == "delivery_mode_conflict"
    assert rig.places() == 0


async def test_the_check_admits_a_reduce_binding_and_refuses_a_malformed_one() -> None:
    reduce_row: dict[str, Any] = {
        "side": "sell",
        "max_quantity": 100,
        "max_notional_krw": 1_090_000,
        "limit_price_krw": 10_900,
        "position_at_authorization": 120,
        "min_position_after": 20,
        "max_position_after": 120,
        "invalidation_price_krw": None,
        "level_plan_side": "reduce",
        "level_plan_leg": "target",
        "level_plan_delivery": "pre_submit",
    }
    await _insert(_values(uuid4(), **reduce_row))
    await _insert(_values(uuid4(), **{**reduce_row, "level_plan_leg": "stop"}))

    for override in (
        {"side": "buy"},
        {"level_plan_leg": None},
        {"level_plan_leg": "both"},
        {"level_plan_delivery": None},
        {"level_plan_delivery": "now"},
        {"invalidation_price_krw": 9_000},
        {"max_slippage_bps": 1},
        {"min_position_after": 19},
        {"max_position_after": 121},
    ):
        with pytest.raises(DBAPIError):
            await _insert(_values(uuid4(), **{**reduce_row, **override}))
    # A buy binding cannot carry either reduce column.
    for override in ({"level_plan_leg": "target"}, {"level_plan_delivery": "trigger"}):
        with pytest.raises(DBAPIError):
            await _insert(_values(uuid4(), **override))

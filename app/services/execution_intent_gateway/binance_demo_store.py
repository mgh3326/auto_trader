"""hk 8793 — the journal writer of the ``binance_spot_demo`` account.

Same two tables as every E1 account (``review.execution_intents`` and the child
write-ahead journal), same locking order as the Upbit store: the child key first, then
the intent row, then the plan symbol lock. A child row commits before any broker call;
``sending`` therefore means a send may have happened.

Prices are whole units of 1e-8 USDT in ``limit_price_krw`` / ``max_notional_krw`` /
``invalidation_price_krw`` (see ``schemas.execution_intent``); quantities are the
decimal columns Upbit already uses.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.binance_demo_ids import (
    client_order_id_sql,
    e1_client_order_id,
)
from app.core.binance_demo_lifecycle import (
    OwnedPosition,
    binance_demo_buys_enabled,
    bound_root,
    floor_exit_price,
)
from app.models.binance_demo_order_ledger import (
    BLOCKING_ROOT_LIFECYCLE_STATES,
    BinanceDemoOrderLedger,
)
from app.models.crypto_instruments import CryptoInstrument
from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.mock_strategy import MockStrategyOrder
from app.schemas.execution_intent import (
    AnyChild,
    BinanceDemoLevelPlanIntentV3,
    BinanceDemoSubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.binance_demo_decisions import (
    BinanceDecision,
    BinanceFacts,
    check_before_send,
)
from app.services.execution_intent_gateway.binance_demo_issuer import (
    SymbolFilters,
    floor_to_grid,
)
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
    Refusal,
)
from app.services.execution_intent_gateway.level_plan_source import (
    latest_level_plan_version,
)
from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    arm_transaction_timeouts,
)
from app.services.execution_intent_gateway.store import (
    ACCOUNT_BARRIER_SHARED,
    ACCOUNT_LOCK_HELD,
    MAX_INTENT_LIFETIME,
    IntentConflict,
    IntentNotStorable,
    _child_snapshot,
    _intent_snapshot,
    account_barrier_key,
    lock_child_key,
)
from app.services.level_plan_mock_executor.journal import build_episodes
from app.services.level_plans.store import lock_binance_publication
from app.services.level_plans.vocabulary import live_batch_predicate

logger = logging.getLogger(__name__)

#: The plan market and the registry stages that authorize a mock account's issue.
PLAN_MARKET: Final = "binance"
AUTHORIZED_STAGES: Final = frozenset({"mock_running", "live"})
#: hk 8701's ledger states in which an order is settled (nothing left to reconcile).
SETTLED_LEDGER_STATES: Final = ("filled", "closed", "cancelled", "reconciled")


async def python_entry_exposure(
    session: AsyncSession, symbol: str, filters: SymbolFilters | None = None
) -> bool:
    """Read committed Python claims and sellable balances across all versions."""
    order = MockStrategyOrder
    rows = (
        await session.scalars(
            select(order).where(
                order.venue == "binance_spot_demo",
                order.symbol == symbol,
                order.meta["executor"].as_string() == "level_plan_mock",
            )
        )
    ).all()
    books: dict[tuple[str, str | None], list[MockStrategyOrder]] = {}
    for row in rows:
        if row.status == "planned":
            continue
        if row.status in (
            "sending",
            "uncertain",
            "accepted",
            "partially_filled",
        ):
            return True
        books.setdefault((row.account_ref, row.meta.get("arm")), []).append(row)
    quantities = [
        episode.position
        for (_, arm), orders in books.items()
        for episode in build_episodes(orders, arm).values()
        if episode.position > 0
    ]
    if not quantities:
        return False
    if filters is None:
        from app.services.execution_intent_gateway.binance_demo_reads import (
            read_symbol_filters,
        )

        try:
            filters = await read_symbol_filters(symbol)
        except Exception:  # Unreadable exchange rules cannot prove dust.
            return True
    if any(
        not value.is_finite() or value <= 0
        for value in (filters.step_size, filters.min_qty, filters.min_notional)
    ):
        return True
    maximum = floor_exit_price(
        filters.max_price, min_price=filters.min_price, tick_size=filters.tick_size
    )
    for position in quantities:
        quantity = floor_to_grid(position, step=filters.step_size, base=filters.min_qty)
        if quantity >= filters.min_qty and (
            maximum is None or quantity * maximum >= filters.min_notional
        ):
            return True
    return False


_PRIOR_UNSETTLED = text(
    f"""
    SELECT EXISTS (
        SELECT 1
          FROM review.execution_child_requests c
          JOIN review.execution_intents i ON i.id = c.intent_id
          LEFT JOIN public.binance_demo_order_ledger l
            ON l.client_order_id = {client_order_id_sql("c")}
         WHERE i.account = 'binance_spot_demo' AND i.symbol = :symbol
           AND i.id <> :intent_id AND c.action = 'submit'
           AND c.state IN ('sending', 'uncertain', 'accepted')
           AND (l.id IS NULL
                OR l.lifecycle_state NOT IN ('filled', 'closed', 'cancelled',
                                             'reconciled'))
    )
    """
)

#: An equivalent restatement carries the same execution version and side.
_CURRENT_PLAN = text(
    f"""
    SELECT EXISTS (
        SELECT FROM public.level_plans p
         WHERE p.batch_id = (
             SELECT id FROM public.level_plan_batches
              WHERE market = 'binance' AND {live_batch_predicate()}
              ORDER BY observed_at DESC, id DESC LIMIT 1
         )
           AND p.market = 'binance' AND p.symbol = :symbol
           AND p.plan_version = :version AND p.side = :side
           AND p.state = 'active' AND p.mock_only AND p.account_type = 'demo'
           AND p.venue = 'BINANCE' AND p.session = 'crypto_24h'
    )
    """
)


async def symbol_has_manual_root(session: AsyncSession, symbol: str) -> bool:
    ledger = BinanceDemoOrderLedger
    return bool(
        await session.scalar(
            select(ledger.id)
            .join(CryptoInstrument, CryptoInstrument.id == ledger.instrument_id)
            .where(
                CryptoInstrument.venue == "binance",
                CryptoInstrument.venue_symbol == symbol,
                ledger.product == "spot",
                ledger.venue_host == "demo-api.binance.com",
                ledger.parent_client_order_id.is_(None),
                ledger.lifecycle_state.in_(BLOCKING_ROOT_LIFECYCLE_STATES),
                ledger.extra_metadata["source"].as_string()
                == "hk8701-binance-demo-mcp",
                ledger.extra_metadata["e1_claim"].as_boolean().is_distinct_from(True),
                ledger.extra_metadata["operation_owner"]
                .as_string()
                .is_distinct_from("e1"),
            )
            .limit(1)
        )
    )


async def proven_remaining(
    session: AsyncSession,
    *,
    symbol: str,
    account_ref: str,
    root_id: str | None = None,
    exclude_key: str = "",
) -> Decimal:
    position = await _owned_position(
        session,
        symbol=symbol,
        account_ref=account_ref,
        root_id=root_id,
        exclude_key=exclude_key,
    )
    return Decimal(0) if position is None else position.available


async def _owned_position(
    session: AsyncSession,
    *,
    symbol: str,
    account_ref: str,
    root_id: str | None = None,
    exclude_key: str = "",
) -> OwnedPosition | None:
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    return await BinanceDemoLedgerService(session).e1_position(
        symbol=symbol, account_ref=account_ref, root_id=root_id, exclude_key=exclude_key
    )


async def plan_is_current(
    session: AsyncSession, symbol: str, plan_version: int | None, side: str | None
) -> bool:
    if plan_version is None or side is None:
        return False
    return bool(
        await session.scalar(
            _CURRENT_PLAN, {"symbol": symbol, "version": plan_version, "side": side}
        )
    )


async def strategy_authorized(
    session: AsyncSession, strategy: str, *, reader: SqlStrategyReader | None = None
) -> bool:
    """The registry stage of ``strategy`` for market ``binance`` (unreadable: no)."""
    stage = await (reader or SqlStrategyReader(session)).current(strategy)
    return (
        stage is not None
        and stage.strategy_id == strategy
        and stage.stage in AUTHORIZED_STAGES
        and PLAN_MARKET in stage.markets
    )


class IntentRefused(ValueError):
    """``store_intent`` refused the intent. Nothing was stored."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class BinanceReservation:
    """What reserving a Binance demo child produced (the shape of ``store.Reservation``)."""

    intent: IntentSnapshot | None = None
    child: ChildSnapshot | None = None
    is_new: bool = False
    decision: BinanceDecision | None = None
    conflict: bool = False
    refusal_without_row: Refusal | None = None


def _replay_or_conflict(existing: ChildSnapshot, digest: str) -> BinanceReservation:
    if existing.request_digest != digest:
        return BinanceReservation(conflict=True)
    return BinanceReservation(child=existing, is_new=False)


async def load_facts(
    session: AsyncSession,
    intent: IntentSnapshot,
    *,
    exclude_key: str = "",
    strategy_reader: SqlStrategyReader | None = None,
) -> BinanceFacts:
    """Read the facts of one intent. The plan symbol lock orders this read with a
    publisher that stores a newer version of the same plan. ``exclude_key`` leaves
    one child (the one being sent) out of the sells already counted."""
    # Issuance also takes the strategy lock first. Keep the order consistent
    # through reservation and the transport boundary.
    authorized = await strategy_authorized(
        session, intent.strategy, reader=strategy_reader
    )
    await lock_binance_publication(session, shared=True)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
        {"key": f"level-plan:{PLAN_MARKET}:{intent.symbol}"},
    )
    latest = await latest_level_plan_version(
        session, market=PLAN_MARKET, symbol=intent.symbol
    )
    buys_enabled = binance_demo_buys_enabled()
    owns = (
        buys_enabled
        and intent.side == "buy"
        and await python_entry_exposure(session, intent.symbol)
    )
    unsettled = bool(
        await session.scalar(
            _PRIOR_UNSETTLED,
            {"symbol": intent.symbol, "intent_id": intent.intent_id},
        )
    )
    position = None
    if intent.side == "sell" and intent.plan_account_ref:
        position = await _owned_position(
            session,
            symbol=intent.symbol,
            account_ref=intent.plan_account_ref,
            exclude_key=exclude_key,
            root_id=bound_root(intent.authorization_ref),
        )
    return BinanceFacts(
        latest_plan_version=latest,
        prior_unsettled=unsettled,
        executor_owns_plan=owns,
        buys_enabled=buys_enabled,
        strategy_authorized=authorized,
        in_current_batch=await plan_is_current(
            session, intent.symbol, intent.plan_version, intent.level_plan_side
        ),
        remaining_proven=(
            position.available
            if position is not None
            else Decimal(0)
            if intent.side == "sell" and intent.plan_account_ref
            else None
        ),
        exit_price_ceiling=position.exit_price_ceiling
        if position is not None
        else None,
        symbol_has_manual_root=await symbol_has_manual_root(session, intent.symbol),
    )


class BinanceDemoStore:
    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    # ------------------------------------------------------------------ reads

    async def account_of(self, intent_id: UUID) -> str | None:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            account = await session.scalar(
                select(ExecutionIntent.account).where(ExecutionIntent.id == intent_id)
            )
            await session.rollback()
            return account

    async def read_intent(self, intent_id: UUID) -> IntentSnapshot | None:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            row = await session.get(ExecutionIntent, intent_id)
            snapshot = None if row is None else _intent_snapshot(row)
            await session.rollback()
            return snapshot

    async def read_children(self, intent_id: UUID) -> list[ChildSnapshot]:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            rows = await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == intent_id)
                .order_by(ExecutionChildRequest.id)
            )
            children = [_child_snapshot(row) for row in rows]
            await session.rollback()
            return children

    async def facts_before_send(
        self, intent: IntentSnapshot, child_key: str = ""
    ) -> BinanceFacts:
        """The facts read again just before the POST; a failed read raises."""
        async with self._session_factory() as session:
            facts = await load_facts(session, intent, exclude_key=child_key)
            await session.rollback()
            return facts

    async def authorize_claim(
        self,
        session: AsyncSession,
        intent: IntentSnapshot,
        child_id: int,
        child_key: str,
        quantity: Decimal,
        limit_price_e8: int,
    ) -> str | None:
        facts = await load_facts(session, intent, exclude_key=child_key)
        if reason := check_before_send(
            intent,
            facts=facts,
            now=datetime.now(UTC),
            quantity=quantity,
            limit_price_e8=limit_price_e8,
        ):
            return reason
        if not await self._lock_sending_child(
            session,
            intent.intent_id,
            child_id,
            child_key,
            shared=True,
            terms=(quantity, limit_price_e8),
        ):
            return "claim_ownership_lost"
        return None

    @staticmethod
    async def _lock_sending_child(
        session: AsyncSession,
        intent_id: UUID,
        child_id: int,
        child_key: str,
        *,
        shared: bool,
        terms: tuple[Decimal, int] | None = None,
    ) -> bool:
        statement = select(ExecutionChildRequest.id).where(
            ExecutionChildRequest.id == child_id,
            ExecutionChildRequest.idempotency_key == child_key,
            ExecutionChildRequest.intent_id == intent_id,
            ExecutionChildRequest.state == ChildState.SENDING.value,
        )
        if terms is not None:
            quantity, price = terms
            statement = statement.where(
                ExecutionChildRequest.action == "submit",
                ExecutionChildRequest.quantity_decimal == quantity,
                ExecutionChildRequest.limit_price_krw == price,
            )
        return await session.scalar(statement.with_for_update(read=shared)) is not None

    @asynccontextmanager
    async def hold_send_facts(
        self,
        intent: IntentSnapshot,
        child_key: str,
        child_id: int,
        send_session: AsyncSession | None = None,
    ) -> AsyncIterator[BinanceFacts | None]:
        """Keep the registry and publisher ordered with the actual POST."""
        async with (
            self._session_factory()
            if send_session is None
            else nullcontext(send_session)
        ) as session:
            if not await arm_transaction_timeouts(
                session,
                statement_limit_ms=15_000,
                idle_limit_ms=30_000,
                minimum_idle_ms=25_000,
            ):
                raise RuntimeError("cannot hold Binance demo send locks")
            reader = SqlStrategyReader(session, prove_send_lock=True)
            facts = await load_facts(
                session, intent, exclude_key=child_key, strategy_reader=reader
            )
            if not await self._lock_sending_child(
                session, intent.intent_id, child_id, child_key, shared=True
            ):
                yield None
                return
            if facts.strategy_authorized and not await reader.send_lock_still_owned(
                intent.strategy, plan_symbol=intent.symbol, plan_market=PLAN_MARKET
            ):
                raise RuntimeError("lost Binance demo send locks")
            yield facts

    async def finish_unclaimed(
        self, child_id: int, *, intent_id: UUID, child_key: str, now: datetime
    ) -> bool:
        """Finish a stale child only if the claim is absent under its row lock."""
        cid = e1_client_order_id(child_key)
        async with self._session_factory() as session:
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            )
            if not await self._lock_sending_child(
                session, intent_id, child_id, child_key, shared=False
            ):
                return False
            # This must be a separate READ COMMITTED statement, after the lock
            # wait, so a claim committed during that wait is visible.
            claim = await session.scalar(
                select(BinanceDemoOrderLedger.id).where(
                    BinanceDemoOrderLedger.client_order_id == cid
                )
            )
            if claim is not None:
                return False
            await session.execute(
                update(ExecutionChildRequest)
                .where(ExecutionChildRequest.id == child_id)
                .values(
                    state=ChildState.NOT_SENT.value,
                    refusal_reason="lower_guard_refused",
                    result={
                        "status": "not_sent",
                        "client_order_id": cid,
                        "resolver": "no_ledger_row",
                    },
                    finished_at=now,
                )
            )
            await session.commit()
            return True

    # ----------------------------------------------------------------- intent

    async def store_intent(
        self,
        intent: BinanceDemoLevelPlanIntentV3,
        *,
        now: datetime,
        account_lock: tuple[int, int] | None = None,
        **_: Any,
    ) -> None:
        """Insert an authorized intent. Same contents again is a no-op."""
        if intent.expires_at <= now or intent.expires_at - now > MAX_INTENT_LIFETIME:
            raise IntentNotStorable("intent expiry is outside the allowed window")
        digest = contract_digest(intent)
        plan = intent.level_plan
        inventory = intent.inventory
        root_id = bound_root(intent.authorization_ref)
        if intent.side == "buy":
            if not binance_demo_buys_enabled():
                raise IntentNotStorable(Refusal.BINANCE_DEMO_BUYS_DISABLED.value)
            if account_lock is None:
                raise IntentNotStorable("account_lock_lost")
        else:
            if plan.delivery != "trigger":
                raise IntentNotStorable(Refusal.DELIVERY_NOT_APPLICABLE.value)
            if root_id is None:
                raise IntentNotStorable(Refusal.BINANCE_DEMO_ROOT_UNBOUND.value)
        async with self._session_factory() as session:
            try:
                stage = await SqlStrategyReader(session).current(intent.strategy)
            except Exception as exc:  # noqa: BLE001 - unreadable is not approval
                raise IntentNotStorable(Refusal.STRATEGY_UNAVAILABLE.value) from exc
            if (
                stage is None
                or stage.strategy_id != intent.strategy
                or stage.stage not in AUTHORIZED_STAGES
                or PLAN_MARKET not in stage.markets
            ):
                raise IntentNotStorable(Refusal.STRATEGY_NOT_LIVE.value)
            await lock_binance_publication(session, shared=True)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
                {"key": f"level-plan:{PLAN_MARKET}:{intent.symbol}"},
            )
            latest = await latest_level_plan_version(
                session, market=PLAN_MARKET, symbol=intent.symbol
            )
            if latest != plan.plan_version or not await plan_is_current(
                session, intent.symbol, plan.plan_version, plan.side
            ):
                raise IntentNotStorable(Refusal.PLAN_VERSION_STALE.value)
            if await symbol_has_manual_root(session, intent.symbol):
                raise IntentNotStorable(
                    Refusal.BINANCE_DEMO_SYMBOL_HAS_MANUAL_ROOT.value
                )
            if intent.side == "buy" and await python_entry_exposure(
                session, intent.symbol
            ):
                raise IntentNotStorable("python_executor_owns_plan")
            if intent.side == "sell":
                position = await _owned_position(
                    session,
                    symbol=intent.symbol,
                    account_ref=plan.account_ref,
                    root_id=root_id,
                )
                if position is None or position.available < Decimal(
                    intent.max_quantity_decimal
                ):
                    raise IntentNotStorable(Refusal.QUANTITY_CAP_EXCEEDED.value)
            await session.execute(
                insert(ExecutionIntent)
                .values(
                    id=intent.intent_id,
                    schema_version=intent.schema_version,
                    strategy=intent.strategy,
                    account=intent.account,
                    venue=intent.venue,
                    symbol=intent.symbol,
                    side=intent.side,
                    max_quantity=None,
                    max_notional_krw=intent.max_notional_usdt_e8,
                    limit_price_krw=intent.limit_price_usdt_e8,
                    max_slippage_bps=intent.max_slippage_bps,
                    position_at_authorization=None,
                    min_position_after=None,
                    max_position_after=None,
                    max_quantity_decimal=Decimal(intent.max_quantity_decimal),
                    position_at_authorization_decimal=Decimal(
                        inventory.position_at_authorization
                    ),
                    min_position_after_decimal=Decimal(inventory.min_position_after),
                    max_position_after_decimal=Decimal(inventory.max_position_after),
                    decision_ref=intent.decision_ref,
                    level_plan_id=plan.plan_id,
                    level_plan_batch_id=plan.batch_id,
                    scoring_run_id=plan.scoring_run_id,
                    level_plan_side=plan.side,
                    level_plan_leg=plan.leg,
                    level_plan_delivery=plan.delivery,
                    plan_version=plan.plan_version,
                    plan_account_ref=plan.account_ref,
                    plan_venue=plan.venue,
                    plan_session=plan.session,
                    invalidation_price_krw=plan.invalidation_price_e8,
                    policy_version=intent.policy_version,
                    model_version=intent.model_version,
                    authorization_ref=intent.authorization_ref,
                    expires_at=intent.expires_at,
                    intent_digest=digest,
                )
                .on_conflict_do_nothing(index_elements=[ExecutionIntent.id])
            )
            stored = await session.scalar(
                select(ExecutionIntent.intent_digest).where(
                    ExecutionIntent.id == intent.intent_id
                )
            )
            if account_lock is not None:
                key, pid = account_lock
                await session.execute(
                    ACCOUNT_BARRIER_SHARED, {"key": account_barrier_key(key)}
                )
                if not await session.scalar(
                    ACCOUNT_LOCK_HELD,
                    {
                        "pid": pid,
                        "classid": (key >> 32) & 0xFFFFFFFF,
                        "objid": key & 0xFFFFFFFF,
                    },
                ):
                    raise IntentNotStorable("account_lock_lost")
            await session.commit()
        if stored != digest:
            raise IntentConflict("intent id is stored with different contents")

    # ------------------------------------------------------------------ child

    async def _child_by_key(
        self, session: AsyncSession, idempotency_key: str
    ) -> ChildSnapshot | None:
        row = await session.scalar(
            select(ExecutionChildRequest).where(
                ExecutionChildRequest.idempotency_key == idempotency_key
            )
        )
        return None if row is None else _child_snapshot(row)

    async def reserve(
        self,
        request: AnyChild,
        *,
        request_digest: str,
        decide: Callable[
            [IntentSnapshot, list[ChildSnapshot], BinanceFacts], BinanceDecision
        ],
        now_fn: Callable[[], datetime],
    ) -> BinanceReservation:
        if not isinstance(request, BinanceDemoSubmitChild):
            return BinanceReservation(
                refusal_without_row=Refusal.CHILD_SHAPE_INVALID_FOR_ACCOUNT
            )
        key = request.idempotency_key
        async with self._session_factory() as session:
            # The key lock comes first and is held to the commit below.
            await lock_child_key(session, key)
            intent_row = await session.scalar(
                select(ExecutionIntent)
                .where(ExecutionIntent.id == request.intent_id)
                .with_for_update()
            )
            existing = await self._child_by_key(session, key)
            if intent_row is None:
                await session.rollback()
                if existing is not None:
                    return _replay_or_conflict(existing, request_digest)
                return BinanceReservation(refusal_without_row=Refusal.INTENT_NOT_FOUND)
            intent = _intent_snapshot(intent_row)
            if existing is not None:
                await session.rollback()
                return _replay_or_conflict(existing, request_digest)
            if intent.side == "buy" and not binance_demo_buys_enabled():
                return BinanceReservation(
                    refusal_without_row=Refusal.BINANCE_DEMO_BUYS_DISABLED
                )
            try:
                facts = await load_facts(session, intent)
            except Exception as exc:  # noqa: BLE001 - unreadable facts cannot authorize
                logger.error(
                    "binance demo reservation facts failed: error_class=%s",
                    type(exc).__name__,
                )
                await session.rollback()
                return BinanceReservation(
                    refusal_without_row=Refusal.STRATEGY_UNAVAILABLE
                )
            rows = await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == request.intent_id)
                .order_by(ExecutionChildRequest.id)
            )
            children = [_child_snapshot(row) for row in rows]
            # The clock is read under the locks: a wait for them must not let an
            # expired authorization pass on a stale time.
            now = now_fn()
            decision = decide(intent, children, facts)
            if not decision.journal:
                await session.rollback()
                return BinanceReservation(
                    intent=intent,
                    decision=decision,
                    refusal_without_row=decision.refusal,
                )
            refused = decision.refusal is not None
            row = ExecutionChildRequest(
                intent_id=request.intent_id,
                idempotency_key=key,
                request_digest=request_digest,
                action=request.action,
                target_idempotency_key=None,
                quantity=None,
                quantity_decimal=Decimal(request.quantity_decimal),
                limit_price_krw=request.limit_price_e8,
                state=(ChildState.REFUSED if refused else ChildState.SENDING).value,
                refusal_reason=decision.reason if refused else None,
                finished_at=now if refused else None,
            )
            session.add(row)
            try:
                await session.flush()
                reserved = _child_snapshot(row)
                await session.commit()
            except IntegrityError:
                # The key was taken under a different intent.
                await session.rollback()
                existing = await self._child_by_key(session, key)
                await session.rollback()
                if existing is None:
                    raise
                return _replay_or_conflict(existing, request_digest)
            return BinanceReservation(
                intent=intent, child=reserved, is_new=True, decision=decision
            )

    async def finish(
        self,
        child_id: int,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        now: datetime,
        refusal_reason: str | None = None,
    ) -> bool:
        """Record the outcome once; a row that left ``sending`` is never rewritten."""
        values: dict[str, Any] = {
            "state": state.value,
            "broker_order_id": broker_order_id,
            "result": result,
            "finished_at": now,
        }
        if state is ChildState.NOT_SENT:
            values["refusal_reason"] = refusal_reason
        async with self._session_factory() as session:
            outcome = await session.execute(
                update(ExecutionChildRequest)
                .where(
                    ExecutionChildRequest.id == child_id,
                    ExecutionChildRequest.state == ChildState.SENDING.value,
                )
                .values(**values)
            )
            await session.commit()
        return (outcome.rowcount or 0) == 1


__all__ = [
    "AUTHORIZED_STAGES",
    "BinanceDemoStore",
    "BinanceReservation",
    "IntentRefused",
    "SETTLED_LEDGER_STATES",
    "load_facts",
]

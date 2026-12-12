"""ROB-1440 — the only writer of the intent tables.

Each method is one short transaction and no session stays open across a broker
call. :meth:`SqlAlchemyGatewayStore.reserve` holds the intent row lock while it
decides, so concurrent children of one intent cannot both spend the same cap.

ROB-1461 adds the journal reads. Each runs in a ``READ ONLY`` transaction, so a
query cannot write even by accident.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.kis_us_day_shadow import KisUsDayShadowChild
from app.schemas.execution_intent import (
    AlpacaPaperLevelPlanIntentV3,
    ExecutionIntentV1,
    ExecutionIntentV3,
    LevelPlanIntentV3,
    LevelPlanReduceIntentV3,
    LiveKisLevelPlanIntentV3,
    TossLiveLevelPlanIntentV3,
    UpbitLevelPlanIntentV3,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import (
    Child,
    ChildSnapshot,
    ChildState,
    Decision,
    IntentSnapshot,
    Refusal,
)

if TYPE_CHECKING:
    from app.services.execution_intent_gateway.plan_binding import PlanGuard

#: An authorization that outlives a trading day is a standing permission.
MAX_INTENT_LIFETIME: Final = timedelta(hours=24)

Decide = Callable[[IntentSnapshot, Sequence[ChildSnapshot]], Decision]


class IntentNotStorable(ValueError):
    """The intent cannot be stored under its current authorization."""


class IntentConflict(ValueError):
    """The intent id is already stored with different contents."""


@dataclass(frozen=True, slots=True)
class Reservation:
    """What reserving a child produced.

    A forward needs ``is_new`` with an allowing ``decision``. ``intent`` and
    ``decision`` are set only for a new row.
    """

    intent: IntentSnapshot | None = None
    child: ChildSnapshot | None = None
    is_new: bool = False
    decision: Decision | None = None
    conflict: bool = False
    refusal_without_row: Refusal | None = None


@dataclass(frozen=True, slots=True)
class IntentJournal:
    """A stored intent and all its children, in the order they were journaled."""

    intent: IntentSnapshot
    children: tuple[ChildSnapshot, ...]


class GatewayReader(Protocol):
    async def read_intent_journal(self, intent_id: UUID) -> IntentJournal | None: ...

    async def read_child(
        self, idempotency_key: str
    ) -> tuple[UUID, ChildSnapshot] | None: ...


class GatewayStore(Protocol):
    async def read_intent_journal(self, intent_id: UUID) -> IntentJournal | None: ...

    async def reserve(
        self,
        request: Child,
        *,
        request_digest: str,
        decide: Decide,
        now: datetime,
        refuse_new: Refusal | None = None,
    ) -> Reservation: ...

    async def finish(
        self,
        child_id: int,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        now: datetime,
        refusal_reason: str | None = None,
    ) -> bool: ...


async def lock_child_key(session: AsyncSession, idempotency_key: str) -> None:
    """Serialize every decision about one journal key until the transaction ends.

    The journal's keys are unique across all intents and both accounts, so the
    lock is on the key alone. It is the **first** lock a transaction takes:

    * a reservation (kis_mock or upbit_live) takes it before it reads anything
      and holds it until its ``sending`` or ``refused`` row is committed;
    * the Upbit shape refusal (design 5438 §3.3), which journals nothing, takes
      it before it looks the key up.

    So a reader that holds the lock sees either the committed row of that key
    or the certainty that no reservation of it is in flight. Without it, a
    refusal could be answered for a key whose row was inserted and not yet
    committed, and the caller would believe nothing was sent under it.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"review.execution_child_requests.idempotency_key:{idempotency_key}"},
    )


async def shadow_child_key_exists(session: AsyncSession, key: str) -> bool:
    return (
        await session.scalar(
            select(KisUsDayShadowChild.key).where(KisUsDayShadowChild.key == key)
        )
        is not None
    )


def _intent_snapshot(row: ExecutionIntent) -> IntentSnapshot:
    if row.account in ("upbit_live", "binance_spot_demo"):
        return _v2_intent_snapshot(row)
    plan: dict[str, Any] = {}
    if row.schema_version == 3:
        plan = {
            "schema_version": 3,
            "plan_head_id": row.plan_head_id,
            "plan_version": row.plan_version,
            "plan_row_key": row.plan_row_key,
            "plan_account_ref": row.plan_account_ref,
            "plan_venue": row.plan_venue,
            "plan_session": row.plan_session,
            "plan_action": row.plan_action,
            "invalidation_price_krw": row.invalidation_price_krw,
            "level_plan_id": row.level_plan_id,
            "level_plan_batch_id": row.level_plan_batch_id,
            "scoring_run_id": row.scoring_run_id,
            "level_plan_side": row.level_plan_side,
            "level_plan_leg": row.level_plan_leg,
            "level_plan_delivery": row.level_plan_delivery,
            "created_at": row.created_at,
        }
    return IntentSnapshot(
        intent_id=row.id,
        strategy=row.strategy,
        account=row.account,
        venue=row.venue,
        symbol=row.symbol,
        side=row.side,
        max_quantity=row.max_quantity,
        max_notional_krw=row.max_notional_krw,
        limit_price_krw=row.limit_price_krw,
        max_slippage_bps=row.max_slippage_bps,
        position_at_authorization=row.position_at_authorization,
        min_position_after=row.min_position_after,
        max_position_after=row.max_position_after,
        expires_at=row.expires_at,
        **plan,
    )


def _exact(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _v2_intent_snapshot(row: ExecutionIntent) -> IntentSnapshot:
    """An upbit_live row. Its whole-share fields are NULL and are read as 0;
    no rule for this account reads them.
    """
    plan: dict[str, Any] = {}
    if row.schema_version == 3:
        plan = {
            "plan_version": row.plan_version,
            "plan_account_ref": row.plan_account_ref,
            "plan_venue": row.plan_venue,
            "plan_session": row.plan_session,
            "invalidation_price_krw": row.invalidation_price_krw,
            "level_plan_id": row.level_plan_id,
            "level_plan_batch_id": row.level_plan_batch_id,
            "scoring_run_id": row.scoring_run_id,
            "level_plan_side": row.level_plan_side,
            "level_plan_leg": row.level_plan_leg,
            "level_plan_delivery": row.level_plan_delivery,
            "authorization_ref": row.authorization_ref
            if row.account == "binance_spot_demo"
            else "",
        }
    return IntentSnapshot(
        intent_id=row.id,
        strategy=row.strategy,
        account=row.account,
        venue=row.venue,
        symbol=row.symbol,
        side=row.side,
        max_quantity=0,
        max_notional_krw=row.max_notional_krw,
        limit_price_krw=row.limit_price_krw,
        max_slippage_bps=row.max_slippage_bps,
        position_at_authorization=0,
        min_position_after=0,
        max_position_after=0,
        expires_at=row.expires_at,
        schema_version=row.schema_version,
        execution_mode=row.execution_mode,
        mandate_id=row.mandate_id,
        sleeve_id=row.sleeve_id,
        strategy_code_sha=row.strategy_code_sha,
        decision_ref=row.decision_ref,
        origin=row.origin,
        operator_exit_id=row.operator_exit_id,
        max_quantity_decimal=_exact(row.max_quantity_decimal),
        cap_remaining_quantity_decimal=_exact(
            getattr(row, "cap_remaining_quantity_decimal", None)
        ),
        position_at_authorization_decimal=_exact(row.position_at_authorization_decimal),
        min_position_after_decimal=_exact(row.min_position_after_decimal),
        max_position_after_decimal=_exact(row.max_position_after_decimal),
        created_at=row.created_at,
        **plan,
    )


def _child_snapshot(row: ExecutionChildRequest) -> ChildSnapshot:
    return ChildSnapshot(
        child_id=row.id,
        idempotency_key=row.idempotency_key,
        request_digest=row.request_digest,
        action=row.action,
        target_idempotency_key=row.target_idempotency_key,
        quantity=row.quantity,
        limit_price_krw=row.limit_price_krw,
        state=ChildState(row.state),
        refusal_reason=row.refusal_reason,
        broker_order_id=row.broker_order_id,
        result=row.result,
        created_at=row.created_at,
        quantity_decimal=_exact(row.quantity_decimal),
        finished_at=row.finished_at,
    )


def _replay_or_conflict(existing: ChildSnapshot, request_digest: str) -> Reservation:
    if existing.request_digest != request_digest:
        return Reservation(conflict=True)
    return Reservation(child=existing, is_new=False)


def account_barrier_key(lock_key: int) -> int:
    """The barrier between a funding round's lock and its intent commits."""
    return lock_key ^ 0x5A5A5A5A5A5A5A5A


ACCOUNT_BARRIER_SHARED = text(
    "SELECT pg_advisory_xact_lock_shared(CAST(:key AS bigint))"
)
ACCOUNT_LOCK_HELD = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
    "AND granted AND pid = :pid AND objsubid = 1 "
    "AND classid = CAST(:classid AS bigint)::oid "
    "AND objid = CAST(:objid AS bigint)::oid)"
)


class SqlAlchemyGatewayStore:
    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        plan_guard: PlanGuard | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        # hk 6991: decides a v3 child under the plan row lock, inside the
        # reservation transaction. Without it every v3 submit/amend is refused.
        self._plan_guard = plan_guard
        self._environment = os.environ if environment is None else environment

    async def store_intent(
        self,
        intent: (
            ExecutionIntentV1
            | ExecutionIntentV3
            | LevelPlanIntentV3
            | LevelPlanReduceIntentV3
            | LiveKisLevelPlanIntentV3
            | AlpacaPaperLevelPlanIntentV3
            | TossLiveLevelPlanIntentV3
            | UpbitLevelPlanIntentV3
        ),
        *,
        now: datetime,
        quote_observed_at: datetime | None = None,
        quote_max_age_seconds: int | None = None,
        account_lock: tuple[int, int] | None = None,
    ) -> None:
        """Insert an authorized intent. Same contents again is a no-op.

        ``account_lock`` is ``(key, backend pid)`` of a funding round's account
        lock: the insert commits only while that backend still holds the key. A
        shared barrier lock is held to the commit, and a round that takes the
        account lock waits on it before reading reservations, so a lease lost
        between the check and the commit cannot let another round miss this row.

        This is Python's side of the contract: no child request and no executor
        path reaches it.
        """
        if intent.expires_at <= now or intent.expires_at - now > MAX_INTENT_LIFETIME:
            raise IntentNotStorable("intent expiry is outside the allowed window")
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_live_strategy,
            kis_live_enabled,
            kis_live_nxt_sendable,
            toss_live_us_enabled,
        )

        live_kis = isinstance(intent, LiveKisLevelPlanIntentV3)
        if live_kis and not kis_live_enabled(self._environment):
            raise IntentNotStorable(Refusal.KIS_LIVE_DISABLED.value)
        # hk 8459: an NXT intent is also held only while both NXT send switches are
        # on, read before and after the insert like the live switch.
        live_nxt = live_kis and intent.venue == "nxt"
        if live_nxt and not kis_live_nxt_sendable(self._environment):
            raise IntentNotStorable(Refusal.KIS_LIVE_NXT_DISABLED.value)
        # hk 8354: the Toss live US switch is the same kind of gate, checked before
        # and after the insert so a switch turned off mid-write leaves nothing.
        paper_alpaca = isinstance(intent, AlpacaPaperLevelPlanIntentV3)
        live_toss = isinstance(intent, TossLiveLevelPlanIntentV3)
        if live_toss and not toss_live_us_enabled(self._environment):
            raise IntentNotStorable(Refusal.TOSS_LIVE_US_DISABLED.value)
        from app.services.execution_intent_gateway.upbit_live_forwarder import (
            live_enabled,
        )

        live_upbit = isinstance(intent, UpbitLevelPlanIntentV3)
        if live_upbit and not live_enabled(self._environment):
            raise IntentNotStorable(Refusal.UPBIT_LIVE_DISABLED.value)
        digest = contract_digest(intent)
        inventory = intent.inventory
        plan_values: dict[str, Any] = {}
        if isinstance(intent, ExecutionIntentV3):
            from app.services.execution_intent_gateway.plan_binding import (
                row_key_text,
            )

            plan = intent.plan
            plan_values = {
                "plan_head_id": plan.plan_head_id,
                "plan_version": plan.plan_version,
                "plan_row_key": row_key_text(plan.row_key),
                "plan_account_ref": plan.account_ref,
                "plan_venue": plan.venue,
                "plan_session": plan.session,
                "plan_action": plan.action,
                "invalidation_price_krw": plan.invalidation_price_krw,
            }
        elif isinstance(intent, LevelPlanIntentV3):
            binding = intent.level_plan
            plan_values = {
                "level_plan_id": binding.plan_id,
                "level_plan_batch_id": binding.batch_id,
                "scoring_run_id": binding.scoring_run_id,
                "level_plan_side": binding.side,
                "plan_version": binding.plan_version,
                "plan_account_ref": binding.account_ref,
                "plan_venue": binding.venue,
                "plan_session": binding.session,
                "invalidation_price_krw": binding.invalidation_price_krw,
            }
        elif isinstance(intent, LevelPlanReduceIntentV3):
            reduce_binding = intent.level_plan
            plan_values = {
                "level_plan_id": reduce_binding.plan_id,
                "level_plan_batch_id": reduce_binding.batch_id,
                "scoring_run_id": reduce_binding.scoring_run_id,
                "level_plan_side": reduce_binding.side,
                "level_plan_leg": reduce_binding.leg,
                "level_plan_delivery": reduce_binding.delivery,
                "plan_version": reduce_binding.plan_version,
                "plan_account_ref": reduce_binding.account_ref,
                "plan_venue": reduce_binding.venue,
                "plan_session": reduce_binding.session,
                "invalidation_price_krw": None,
            }
        elif isinstance(intent, TossLiveLevelPlanIntentV3):
            toss_binding = intent.level_plan
            plan_values = {
                "level_plan_id": toss_binding.plan_id,
                "level_plan_batch_id": toss_binding.batch_id,
                "scoring_run_id": toss_binding.scoring_run_id,
                "level_plan_side": toss_binding.side,
                "plan_version": toss_binding.plan_version,
                "plan_account_ref": toss_binding.account_ref,
                "plan_venue": toss_binding.venue,
                "plan_session": toss_binding.session,
                "invalidation_price_krw": toss_binding.invalidation_price_krw,
            }
        elif isinstance(
            intent,
            (
                AlpacaPaperLevelPlanIntentV3,
                LiveKisLevelPlanIntentV3,
                UpbitLevelPlanIntentV3,
            ),
        ):
            binding = intent.level_plan
            plan_values = {
                "level_plan_id": binding.plan_id,
                "level_plan_batch_id": binding.batch_id,
                "scoring_run_id": binding.scoring_run_id,
                "level_plan_side": binding.side,
                "level_plan_leg": binding.leg,
                "level_plan_delivery": binding.delivery,
                "plan_version": binding.plan_version,
                "plan_account_ref": binding.account_ref,
                "plan_venue": binding.venue,
                "plan_session": binding.session,
                "invalidation_price_krw": binding.invalidation_price_krw,
            }
        async with self._session_factory() as session:
            if live_upbit:
                try:
                    live = await check_live_strategy(
                        SqlStrategyReader(session),
                        strategy=intent.strategy,
                        market="upbit",
                    )
                except Exception as exc:  # noqa: BLE001 - unreadable is not approval
                    raise IntentNotStorable(Refusal.STRATEGY_UNAVAILABLE.value) from exc
                if not live:
                    raise IntentNotStorable(Refusal.STRATEGY_NOT_LIVE.value)
                from app.services.execution_intent_gateway.level_plan_source import (
                    latest_level_plan_version,
                )

                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
                    {"key": f"level-plan:upbit:{intent.symbol}"},
                )
                latest = await latest_level_plan_version(
                    session, market="upbit", symbol=intent.symbol
                )
                if latest != intent.level_plan.plan_version:
                    raise IntentNotStorable(Refusal.PLAN_VERSION_STALE.value)
            if live_toss or paper_alpaca:
                # hk 8354: the issuer checked the version before it waited on the
                # broker's cash and settlement, so the publisher may have committed
                # a newer version since. Re-check it inside this insert's own
                # transaction, under the publisher's symbol lock, so an intent is
                # never stored for a version that has been superseded.
                if intent.level_plan is None:
                    raise IntentNotStorable(Refusal.PLAN_VERSION_STALE.value)
                plan_version = intent.level_plan.plan_version
                from app.services.execution_intent_gateway.level_plan_source import (
                    MARKET_OF_VENUE,
                    latest_level_plan_version,
                )

                market = MARKET_OF_VENUE.get(intent.level_plan.venue or "")
                if market is None:
                    raise IntentNotStorable(Refusal.PLAN_VERSION_STALE.value)
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
                    {"key": f"level-plan:{market}:{intent.symbol}"},
                )
                latest = await latest_level_plan_version(
                    session, market=market, symbol=intent.symbol
                )
                if latest != plan_version:
                    raise IntentNotStorable(Refusal.PLAN_VERSION_STALE.value)
            if paper_alpaca:
                from app.services.execution_intent_gateway.live_authority import (
                    check_alpaca_paper_strategy,
                )

                if not await check_alpaca_paper_strategy(
                    SqlStrategyReader(session), intent.strategy
                ):
                    raise IntentNotStorable(Refusal.STRATEGY_NOT_LIVE.value)
            if live_kis and not await check_live_strategy(
                SqlStrategyReader(session), strategy=intent.strategy, market="kr"
            ):
                raise IntentNotStorable(Refusal.STRATEGY_NOT_LIVE.value)
            if live_toss and not await check_live_strategy(
                SqlStrategyReader(session), strategy=intent.strategy, market="us"
            ):
                raise IntentNotStorable(Refusal.STRATEGY_NOT_LIVE.value)
            await session.execute(
                insert(ExecutionIntent)
                .values(
                    **plan_values,
                    id=intent.intent_id,
                    schema_version=intent.schema_version,
                    strategy=intent.strategy,
                    account=intent.account,
                    venue=intent.venue,
                    symbol=intent.symbol,
                    side=intent.side,
                    max_quantity=None if live_upbit else intent.max_quantity,
                    max_notional_krw=intent.max_notional_krw,
                    limit_price_krw=intent.limit_price_krw,
                    max_slippage_bps=intent.max_slippage_bps,
                    position_at_authorization=(
                        None if live_upbit else inventory.position_at_authorization
                    ),
                    min_position_after=None
                    if live_upbit
                    else inventory.min_position_after,
                    max_position_after=None
                    if live_upbit
                    else inventory.max_position_after,
                    max_quantity_decimal=(
                        Decimal(intent.max_quantity_decimal) if live_upbit else None
                    ),
                    cap_remaining_quantity_decimal=(
                        Decimal(intent.cap_remaining_quantity_decimal)
                        if live_upbit
                        and intent.cap_remaining_quantity_decimal is not None
                        else None
                    ),
                    position_at_authorization_decimal=(
                        Decimal(inventory.position_at_authorization)
                        if live_upbit
                        else None
                    ),
                    min_position_after_decimal=(
                        Decimal(inventory.min_position_after) if live_upbit else None
                    ),
                    max_position_after_decimal=(
                        Decimal(inventory.max_position_after) if live_upbit else None
                    ),
                    execution_mode="live" if live_upbit else None,
                    decision_ref=intent.decision_ref if live_upbit else None,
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
            if live_kis and not kis_live_enabled(self._environment):
                raise IntentNotStorable(Refusal.KIS_LIVE_DISABLED.value)
            if live_nxt and not kis_live_nxt_sendable(self._environment):
                raise IntentNotStorable(Refusal.KIS_LIVE_NXT_DISABLED.value)
            if live_toss and not toss_live_us_enabled(self._environment):
                raise IntentNotStorable(Refusal.TOSS_LIVE_US_DISABLED.value)
            if live_upbit and not live_enabled(self._environment):
                raise IntentNotStorable(Refusal.UPBIT_LIVE_DISABLED.value)
            needs_quote = (live_upbit and intent.side == "buy") or (
                (live_upbit or live_kis)
                and intent.side == "sell"
                and intent.level_plan is not None
                and not (
                    intent.level_plan.delivery == "pre_submit"
                    and intent.level_plan.leg == "target"
                )
            )
            if needs_quote:
                # Recheck after all database waits, before commit. A once-fresh
                # quote must not become an authorization after a long lock wait.
                observed = quote_observed_at
                current = await session.scalar(select(func.clock_timestamp()))
                max_age = 5 if intent.side == "buy" else quote_max_age_seconds
                if (
                    observed is None
                    or observed.utcoffset() is None
                    or current is None
                    or current.utcoffset() is None
                    or max_age is None
                    or max_age < 0
                    or not timedelta(0)
                    <= current - observed
                    <= timedelta(seconds=max_age)
                ):
                    raise IntentNotStorable("quote_stale")
            if account_lock is not None:
                key, pid = account_lock
                await session.execute(
                    ACCOUNT_BARRIER_SHARED, {"key": account_barrier_key(key)}
                )
                held = await session.scalar(
                    ACCOUNT_LOCK_HELD,
                    {
                        "pid": pid,
                        "classid": (key >> 32) & 0xFFFFFFFF,
                        "objid": key & 0xFFFFFFFF,
                    },
                )
                if not held:
                    raise IntentNotStorable("account_lock_lost")
            await session.commit()
        if stored != digest:
            raise IntentConflict("intent id is stored with different contents")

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
        request: Child,
        *,
        request_digest: str,
        decide: Decide,
        now: datetime,
        refuse_new: Refusal | None = None,
    ) -> Reservation:
        key = request.idempotency_key
        async with self._session_factory() as session:
            # hk 5441: the journal is shared with upbit_live. The key lock comes
            # first and is held until this reservation commits.
            await lock_child_key(session, key)
            if await shadow_child_key_exists(session, key):
                return Reservation(conflict=True)
            intent_row = await session.scalar(
                select(ExecutionIntent)
                .where(ExecutionIntent.id == request.intent_id)
                .with_for_update()
            )
            if intent_row is None:
                existing = await self._child_by_key(session, key)
                await session.rollback()
                if existing is not None:
                    return _replay_or_conflict(existing, request_digest)
                return Reservation(refusal_without_row=Refusal.INTENT_NOT_FOUND)

            intent = _intent_snapshot(intent_row)
            existing = await self._child_by_key(session, key)
            if existing is not None:
                await session.rollback()
                return _replay_or_conflict(existing, request_digest)

            if refuse_new is not None:
                await session.rollback()
                return Reservation(refusal_without_row=refuse_new)

            rows = await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == request.intent_id)
                .order_by(ExecutionChildRequest.id)
            )
            children = [_child_snapshot(row) for row in rows]
            if intent.account == "alpaca_paper" and request.action == "cancel":
                from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
                    paper_cancel_children,
                )

                children = await paper_cancel_children(session, intent, children)
            decision = await self._plan_decision(session, intent, request.action)
            if decision is None:
                decision = decide(intent, children)
            refused = decision.refusal is not None
            row = ExecutionChildRequest(
                intent_id=request.intent_id,
                idempotency_key=key,
                request_digest=request_digest,
                action=request.action,
                target_idempotency_key=getattr(request, "target_idempotency_key", None),
                quantity=getattr(request, "quantity", None),
                limit_price_krw=getattr(request, "limit_price_krw", None),
                state=(ChildState.REFUSED if refused else ChildState.SENDING).value,
                refusal_reason=decision.refusal.value if refused else None,
                finished_at=now if refused else None,
            )
            session.add(row)
            try:
                await session.flush()
                reserved = _child_snapshot(row)
                await session.commit()
            except IntegrityError:
                # The key was taken under a different intent, whose row lock this
                # transaction does not hold.
                await session.rollback()
                existing = await self._child_by_key(session, key)
                await session.rollback()
                if existing is None:
                    raise
                return _replay_or_conflict(existing, request_digest)
            return Reservation(
                intent=intent, child=reserved, is_new=True, decision=decision
            )

    async def _plan_decision(
        self, session: AsyncSession, intent: IntentSnapshot, action: str
    ) -> Decision | None:
        """hk 6991: the v3 refusal, decided under the plan row lock, or ``None``.

        Taken after the key lock, the intent row lock and the replay check, so a
        retry of a known key still replays its first answer (design 6939 R1).
        """
        if intent.schema_version != 3 or action == "cancel":
            return None
        if self._plan_guard is None:
            return Decision(refusal=Refusal.PLAN_GUARD_UNAVAILABLE)
        refusal = await self._plan_guard.at_reservation(session, intent, action)
        return None if refusal is None else Decision(refusal=refusal)

    async def read_intent_journal(self, intent_id: UUID) -> IntentJournal | None:
        """The recorded state of one intent. Takes no lock and cannot write."""
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            intent_row = await session.scalar(
                select(ExecutionIntent).where(ExecutionIntent.id == intent_id)
            )
            if intent_row is None:
                await session.rollback()
                return None
            rows = await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == intent_id)
                .order_by(ExecutionChildRequest.id)
            )
            journal = IntentJournal(
                intent=_intent_snapshot(intent_row),
                children=tuple(_child_snapshot(row) for row in rows),
            )
            await session.rollback()
            return journal

    async def read_child(
        self, idempotency_key: str
    ) -> tuple[UUID, ChildSnapshot] | None:
        """One recorded child by its key. Takes no lock and cannot write."""
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            row = await session.scalar(
                select(ExecutionChildRequest).where(
                    ExecutionChildRequest.idempotency_key == idempotency_key
                )
            )
            found = None if row is None else (row.intent_id, _child_snapshot(row))
            await session.rollback()
            return found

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
        """Record the outcome once; a row that left ``sending`` is never rewritten.

        ``refusal_reason`` is written only with ``not_sent`` (hk 6991, v3).
        """
        if (state is ChildState.NOT_SENT) != (refusal_reason is not None):
            raise ValueError("not_sent needs a reason and only not_sent has one")
        values: dict[str, Any] = {}
        if refusal_reason is not None:
            values["refusal_reason"] = refusal_reason
        async with self._session_factory() as session:
            outcome = await session.execute(
                update(ExecutionChildRequest)
                .where(
                    ExecutionChildRequest.id == child_id,
                    ExecutionChildRequest.state == ChildState.SENDING.value,
                )
                .values(
                    state=state.value,
                    broker_order_id=broker_order_id,
                    result=result,
                    finished_at=now,
                    **values,
                )
            )
            await session.commit()
        return (outcome.rowcount or 0) == 1

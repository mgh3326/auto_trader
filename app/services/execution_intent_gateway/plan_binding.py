"""hk 6991 — v3 intents: supersession at reservation and pre-send (design 6939 §5).

A v3 intent is bound to one published daily_plan row ``(plan_head_id,
plan_version, row_key)``, or (hk 8004) to one level plan version ``(level_plan_id,
level_plan_batch_id, scoring_run_id, plan_version)``. Two refusals follow from
either binding:

* ``plan_version_stale`` — the latest published seq in which the bound row's
  execution fields changed is greater than the intent's ``plan_version``.
  Staleness is per row: a publish that changes other rows, or a ``fill``-kind
  version, leaves the intent sendable. For a level plan intent the latest version
  is ``max(plan_version)`` of ``public.level_plans`` for the intent's market and
  symbol: every batch mints a newer version per symbol (even with unchanged
  numbers) and the newest one, active or watch, is the only one that may trade.
* ``prior_intent_unsettled`` — a new submit while another v3 intent on the same
  (account, symbol, venue) has a send in flight (``sending``/``uncertain``) or an
  order without terminal ledger evidence. Uncertain is never resent.

Both are decided under the per-row advisory lock of
:mod:`app.services.daily_plan.row_lock`, taken by the child reservation (inside
the reservation transaction) and by the pre-send hook, which holds it through
the adapter's first send. A cancel is never checked here: old-version orders
stay cancellable (ROB-1440 rule).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
from typing import Any, Final, Protocol

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.execution_intent import (
    AlpacaPaperLevelPlanIntentV3,
    ExecutionIntentV3,
    LevelPlanIntentV3,
    LevelPlanReduceIntentV3,
    LiveKisLevelPlanIntentV3,
    UpbitLevelPlanIntentV3,
)
from app.services.daily_plan.row_lock import lock_plan_row
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
    Refusal,
    _root_of,
)

logger = logging.getLogger(__name__)
LIVE_PLAN_GUARD_BUDGET_SECONDS = 60.0
LIVE_PLAN_DB_IDLE_TIMEOUT_MS = 75_000

#: Why a reserved v3 child was proven never to have reached the broker. The
#: journal trigger accepts ``sending -> not_sent`` on a v3 intent only with one
#: of these; a test pins the two lists.
V3_NOT_SENT_REASONS: Final[frozenset[str]] = frozenset(
    {Refusal.PLAN_VERSION_STALE.value, Refusal.PRIOR_INTENT_UNSETTLED.value}
)

#: kis_mock ledger lifecycle states that prove an order is finished and its
#: fills reconciled. Anything else (open, stale, failed, anomaly, absent) is not.
SETTLED_LEDGER_STATES: Final = frozenset({"reconciled", "cancelled", "expired"})


def ledger_row_settled(state: str | None, detail: Any) -> bool:
    """A ledger row that proves its order finished.

    A soft cancel also writes ``cancelled`` but may leave the order live at the
    broker; only ``broker_cancel_confirmed is True`` makes a cancel terminal
    (the same rule as ``query._ledger_proves_gone``).
    """
    if state not in SETTLED_LEDGER_STATES:
        return False
    if state == "cancelled":
        return (
            isinstance(detail, Mapping)
            and detail.get("broker_cancel_confirmed") is True
        )
    return True


def row_key_text(key: Sequence[str | None]) -> str:
    return json.dumps(list(key), separators=(",", ":"))


def row_key_of(intent: IntentSnapshot) -> tuple[str, str, str, str | None]:
    if intent.plan_row_key is None:
        raise ValueError("intent has no plan binding")
    kind, market, symbol, account = json.loads(intent.plan_row_key)
    return kind, market, symbol, account


def is_plan_bound(intent: IntentSnapshot) -> bool:
    return intent.schema_version == 3


def order_roots(children: Sequence[ChildSnapshot]) -> set[str]:
    """Orders the intent may have placed, by their submit key."""
    by_key = {child.idempotency_key: child for child in children}
    return {
        _root_of(child.idempotency_key, by_key)
        for child in children
        if child.action in ("submit", "amend") and child.state not in NEVER_SENT_STATES
    }


def intent_unsettled(
    children: Sequence[ChildSnapshot], terminal: Mapping[str, bool]
) -> bool:
    """Whether a prior intent still has anything open or unknown.

    ``terminal`` maps an order root to whether ledger evidence proves it
    finished; a missing root is not proven.
    """
    if any(c.state in (ChildState.SENDING, ChildState.UNCERTAIN) for c in children):
        return True
    return any(terminal.get(root) is not True for root in order_roots(children))


def plan_refusal(
    intent: IntentSnapshot,
    *,
    action: str,
    latest_change_seq: int | None,
    prior_unsettled: bool,
) -> Refusal | None:
    """The v3 decision. ``None`` allows the child (other rules still apply)."""
    if action == "cancel":
        return None
    if (
        latest_change_seq is None
        or intent.plan_version is None
        or latest_change_seq > intent.plan_version
    ):
        # A row that has no published change at all cannot be the row the intent
        # was issued from: refuse as stale rather than trust the binding.
        return Refusal.PLAN_VERSION_STALE
    if action == "submit" and prior_unsettled:
        return Refusal.PRIOR_INTENT_UNSETTLED
    return None


class PlanFacts(Protocol):
    """What the v3 rule reads, inside a transaction holding the row lock."""

    async def latest_change_seq(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> int | None: ...

    async def prior_unsettled(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool: ...

    async def upbit_reduce_exceeds_plan(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool: ...

    async def alpaca_reduce_exceeds_plan(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool: ...


class PlanGuard(Protocol):
    async def at_reservation(
        self, session: AsyncSession, intent: IntentSnapshot, action: str
    ) -> Refusal | None: ...

    def pre_send(
        self, intent: IntentSnapshot, action: str
    ) -> AbstractAsyncContextManager[Refusal | None]: ...


class SettlementReader(Protocol):
    async def terminal(
        self, session: AsyncSession, roots: Iterable[str]
    ) -> dict[str, bool]: ...


class KisMockLedgerSettlement:
    """Terminal evidence of gateway-origin kis_mock orders, from the order ledger.

    An order is finished when every ledger row correlated to its root key is in
    :data:`SETTLED_LEDGER_STATES`, and there is at least one. No row is not
    proven: the ledger row is written after the send.
    """

    async def terminal(
        self, session: AsyncSession, roots: Iterable[str]
    ) -> dict[str, bool]:
        from app.models.review import KISMockOrderLedger
        from app.services.execution_intent_gateway.kis_mock_forwarder import (
            order_correlation_id,
        )

        by_correlation = {order_correlation_id(root): root for root in roots}
        if not by_correlation:
            return {}
        result = await session.execute(
            select(
                KISMockOrderLedger.correlation_id,
                KISMockOrderLedger.lifecycle_state,
                KISMockOrderLedger.last_reconcile_detail,
            ).where(KISMockOrderLedger.correlation_id.in_(list(by_correlation)))
        )
        terminal: dict[str, bool] = {}
        for correlation, state, detail in result:
            root = by_correlation[correlation]
            terminal[root] = terminal.get(root, True) and ledger_row_settled(
                state, detail
            )
        return terminal


class KisLiveLedgerSettlement:
    """hk 8274 rule A: a live order root is settled only by a recorded final fill.

    The fact comes from a complete exact-order/day broker inquiry and must still
    equal ``execution_ledger_in_effect`` when it is read
    (:func:`kis_live_final_fill.read_live_settlement`). A cancel ACK, an empty
    ledger, a ``filled``/``cancelled`` ledger status alone prove nothing.
    """

    async def settled(
        self, session: AsyncSession, roots: Iterable[str]
    ) -> Mapping[str, object]:
        from app.services.execution_intent_gateway.kis_live_final_fill import (
            read_live_settlement,
        )

        return await read_live_settlement(session, roots)

    async def terminal(
        self, session: AsyncSession, roots: Iterable[str]
    ) -> dict[str, bool]:
        wanted = list(roots)
        settled = await self.settled(session, wanted)
        return {root: root in settled for root in wanted}


class SqlPlanFacts:
    def __init__(self, settlement: SettlementReader) -> None:
        self._settlement = settlement
        self._live_settlement = KisLiveLedgerSettlement()

    async def latest_change_seq(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> int | None:
        if intent.level_plan_id is not None:
            from app.services.execution_intent_gateway.level_plan_source import (
                MARKET_OF_VENUE,
                latest_level_plan_version,
            )

            market = (
                "kr_nxt"
                if intent.account == "kis_live" and intent.plan_venue == "NXT"
                else MARKET_OF_VENUE.get(intent.plan_venue or "")
            )
            if market is None:
                return None
            return await latest_level_plan_version(
                session, market=market, symbol=intent.symbol
            )
        from app.services.daily_plan.store import row_change_seq

        if intent.plan_head_id is None:
            return None
        return await row_change_seq(
            session, head_id=intent.plan_head_id, key=row_key_of(intent)
        )

    async def prior_unsettled(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool:
        from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
        from app.services.execution_intent_gateway.store import _child_snapshot

        others = list(
            await session.scalars(
                select(ExecutionIntent.id).where(
                    ExecutionIntent.schema_version == 3,
                    ExecutionIntent.plan_account_ref == intent.plan_account_ref,
                    ExecutionIntent.symbol == intent.symbol,
                    ExecutionIntent.plan_venue == intent.plan_venue,
                    ExecutionIntent.id != intent.intent_id,
                )
            )
        )
        for other in others:
            children = [
                _child_snapshot(row)
                for row in await session.scalars(
                    select(ExecutionChildRequest)
                    .where(ExecutionChildRequest.intent_id == other)
                    .order_by(ExecutionChildRequest.id)
                )
            ]
            if intent.account == "upbit_live":
                from app.services.execution_intent_gateway.level_plan_source import (
                    upbit_settled_in_session,
                )

                submits = [
                    child
                    for child in children
                    if child.action == "submit" and child.state not in NEVER_SENT_STATES
                ]
                other_row = await session.get(ExecutionIntent, other)
                if other_row is None:
                    return True
                from app.services.execution_intent_gateway.store import _intent_snapshot

                settled = await upbit_settled_in_session(
                    session, _intent_snapshot(other_row), submits
                )
                if any(child.idempotency_key not in settled for child in submits):
                    return True
                continue
            if intent.account == "kis_live":
                from app.services.execution_intent_gateway.kis_live_final_fill import (
                    live_intent_unsettled,
                    live_order_roots,
                )

                settled = await self._live_settlement.settled(
                    session, live_order_roots(children)
                )
                if live_intent_unsettled(children, settled):
                    return True
                continue
            if intent.account == "alpaca_paper":
                from app.models.mock_strategy import MockStrategyOrder
                from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
                    broker_client_id,
                    intent_account_ref,
                )
                from app.services.execution_intent_gateway.store import _intent_snapshot

                if not order_roots(children):
                    continue
                previous = await session.get(ExecutionIntent, other)
                if previous is None:
                    return True
                journal = await session.scalar(
                    select(MockStrategyOrder).where(
                        MockStrategyOrder.client_order_id
                        == broker_client_id(_intent_snapshot(previous))
                    )
                )
                if (
                    journal is None
                    or intent_account_ref(journal.account_ref)
                    != intent.plan_account_ref
                    or journal.episode_id != str(other)
                    or (
                        journal.meta.get("terminal") is not True
                        and journal.meta.get("no_order_proven") is not True
                    )
                ):
                    return True
                continue
            if intent.account == "toss_live":
                from app.services.execution_intent_gateway.kis_live_final_fill import (
                    live_intent_unsettled,
                    live_order_roots,
                )
                from app.services.execution_intent_gateway.toss_live_final_fill import (
                    read_toss_settlement,
                    toss_order_ids_of,
                )

                roots = live_order_roots(children)
                settled = await read_toss_settlement(
                    session, toss_order_ids_of(children, roots)
                )
                if live_intent_unsettled(children, settled):
                    return True
                continue
            roots = order_roots(children)
            terminal = await self._settlement.terminal(session, roots)
            if intent_unsettled(children, terminal):
                return True
        return False

    async def alpaca_reduce_exceeds_plan(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool:
        from app.models.level_plan import plans
        from app.models.mock_strategy import MockStrategyOrder

        approved = await session.scalar(
            select(plans.c.quantity).where(
                plans.c.id == intent.level_plan_id,
                plans.c.plan_version == intent.plan_version,
                plans.c.market == "us",
                plans.c.side == "reduce",
                plans.c.account_type == "mock",
            )
        )
        if not isinstance(approved, Decimal) or not approved.is_finite():
            return True
        filled = Decimal(0)
        rows = await session.scalars(
            select(MockStrategyOrder).where(
                MockStrategyOrder.venue == "alpaca_paper",
                MockStrategyOrder.strategy_id == intent.strategy,
                MockStrategyOrder.symbol == intent.symbol,
                MockStrategyOrder.side == "sell",
                MockStrategyOrder.meta["plan_version"].as_integer()
                == intent.plan_version,
                MockStrategyOrder.meta["intent_account_ref"].as_string()
                == intent.plan_account_ref,
            )
        )
        for row in rows:
            amount = Decimal(row.meta.get("filled_qty", "0"))
            if (
                row.qty is None
                or not amount.is_finite()
                or not 0 <= amount <= row.qty
                or amount != amount.to_integral_value()
            ):
                return True
            filled += amount
        return filled + intent.max_quantity > approved

    async def upbit_reduce_exceeds_plan(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> bool:
        """An already issued sibling leg cannot reuse this plan's filled quantity.

        The current intent's entire cap is reserved against the original plan, so
        a leg issued before a sibling filled cannot spend that fill again. A leg
        issued afterwards has already had those fills subtracted by the issuer.
        This runs under the same row lock as the unsettled-order check and send.
        """
        from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
        from app.models.level_plan import plans
        from app.services.execution_intent_gateway.level_plan_source import (
            upbit_settled_in_session,
        )
        from app.services.execution_intent_gateway.store import (
            _child_snapshot,
            _intent_snapshot,
        )

        approved = await session.scalar(
            select(plans.c.quantity).where(
                plans.c.id == intent.level_plan_id,
                plans.c.market == "upbit",
                plans.c.symbol == intent.symbol,
                plans.c.plan_version == intent.plan_version,
                plans.c.account_type == "live",
                plans.c.side == "reduce",
            )
        )
        current = intent.max_quantity_decimal
        if (
            not isinstance(approved, Decimal)
            or not approved.is_finite()
            or approved <= 0
            or current is None
            or not current.is_finite()
            or current <= 0
        ):
            return True
        siblings = list(
            await session.scalars(
                select(ExecutionIntent).where(
                    ExecutionIntent.schema_version == 3,
                    ExecutionIntent.account == "upbit_live",
                    ExecutionIntent.plan_account_ref == intent.plan_account_ref,
                    ExecutionIntent.symbol == intent.symbol,
                    ExecutionIntent.plan_venue == intent.plan_venue,
                    ExecutionIntent.plan_version == intent.plan_version,
                    ExecutionIntent.level_plan_side == "reduce",
                    ExecutionIntent.side == "sell",
                    ExecutionIntent.id != intent.intent_id,
                )
            )
        )
        filled = Decimal(0)
        for row in siblings:
            children = [
                _child_snapshot(child)
                for child in await session.scalars(
                    select(ExecutionChildRequest)
                    .where(ExecutionChildRequest.intent_id == row.id)
                    .order_by(ExecutionChildRequest.id)
                )
            ]
            submits = [
                child
                for child in children
                if child.action == "submit" and child.state not in NEVER_SENT_STATES
            ]
            settled = await upbit_settled_in_session(
                session, _intent_snapshot(row), submits
            )
            if any(child.idempotency_key not in settled for child in submits):
                return True
            filled += sum((settled[c.idempotency_key] for c in submits), Decimal(0))
        return filled + current > approved


async def decide_under_lock(
    session: AsyncSession, facts: PlanFacts, intent: IntentSnapshot, action: str
) -> Refusal | None:
    """Take the row lock in ``session`` and decide. Caller owns the transaction."""
    if action == "cancel":
        return None
    if intent.plan_account_ref is None or intent.plan_venue is None:
        return Refusal.PLAN_VERSION_STALE
    await lock_plan_row(
        session, intent.plan_account_ref, intent.symbol, intent.plan_venue
    )
    if intent.account == "alpaca_paper":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:us:{intent.symbol}"},
        )
    latest = await facts.latest_change_seq(session, intent)
    prior = action == "submit" and await facts.prior_unsettled(session, intent)
    refusal = plan_refusal(
        intent, action=action, latest_change_seq=latest, prior_unsettled=prior
    )
    if refusal is not None:
        return refusal
    if (
        action == "submit"
        and intent.account == "upbit_live"
        and intent.level_plan_side == "reduce"
        and await facts.upbit_reduce_exceeds_plan(session, intent)
    ):
        return Refusal.QUANTITY_CAP_EXCEEDED
    return None


class SqlPlanGuard:
    """The DB-backed guard. The reservation check runs in the store's own
    transaction; the pre-send check opens one and holds it through the send.
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        facts: PlanFacts | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._facts = facts or SqlPlanFacts(KisMockLedgerSettlement())

    async def at_reservation(
        self, session: AsyncSession, intent: IntentSnapshot, action: str
    ) -> Refusal | None:
        if intent.account == "upbit_live":
            if intent.level_plan_id is None:
                return Refusal.STRATEGY_UNAVAILABLE
            refusal = await decide_under_lock(session, self._facts, intent, action)
            if refusal is not None:
                return refusal
            from app.services.execution_intent_gateway.live_authority import (
                SqlStrategyReader,
                check_live_strategy,
            )

            # An unreadable registry raises to the Upbit store, which rolls the
            # failed transaction back and refuses without a row.
            live = await check_live_strategy(
                SqlStrategyReader(session), strategy=intent.strategy, market="upbit"
            )
            if not live:
                return Refusal.STRATEGY_NOT_LIVE
            return None
        refusal = await decide_under_lock(session, self._facts, intent, action)
        if intent.account == "alpaca_paper" and action == "submit" and refusal is None:
            return await self._alpaca_strategy(session, intent)
        live_market = {"kis_live": "kr", "toss_live": "us"}.get(intent.account)
        if refusal is not None or action == "cancel" or live_market is None:
            return refusal
        if intent.level_plan_id is None:
            return Refusal.STRATEGY_UNAVAILABLE
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_live_strategy,
        )

        try:
            live = await check_live_strategy(
                SqlStrategyReader(session),
                strategy=intent.strategy,
                market=live_market,
            )
        except Exception as exc:  # noqa: BLE001 - unreadable authority fails closed
            logger.error("strategy check failed: error_class=%s", type(exc).__name__)
            return Refusal.STRATEGY_UNAVAILABLE
        return None if live else Refusal.STRATEGY_NOT_LIVE

    async def _alpaca_strategy(
        self, session: AsyncSession, intent: IntentSnapshot
    ) -> Refusal | None:
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_alpaca_paper_strategy,
        )

        if not await check_alpaca_paper_strategy(
            SqlStrategyReader(session), intent.strategy
        ):
            return Refusal.STRATEGY_NOT_LIVE
        if intent.side == "sell" and await self._facts.alpaca_reduce_exceeds_plan(
            session, intent
        ):
            return Refusal.QUANTITY_CAP_EXCEEDED
        return None

    @asynccontextmanager
    async def pre_send(
        self, intent: IntentSnapshot, action: str
    ) -> AsyncIterator[Refusal | None]:
        async with self._session_factory() as session:
            if (
                intent.account in ("kis_live", "toss_live", "upbit_live")
                and action == "submit"
            ):
                from app.services.execution_intent_gateway.live_authority import (
                    arm_transaction_timeouts,
                )

                if not await arm_transaction_timeouts(
                    session,
                    statement_limit_ms=15_000,
                    idle_limit_ms=LIVE_PLAN_DB_IDLE_TIMEOUT_MS,
                    minimum_idle_ms=int(LIVE_PLAN_GUARD_BUDGET_SECONDS * 1000) + 2_000,
                ):
                    raise RuntimeError("plan guard timeout is too short for live send")
            # The lock and the read share this transaction; it ends (and the
            # lock is released) only after the caller's first send returned.
            refusal = await decide_under_lock(session, self._facts, intent, action)
            if (
                intent.account == "alpaca_paper"
                and action == "submit"
                and refusal is None
            ):
                refusal = await self._alpaca_strategy(session, intent)
            try:
                yield refusal
            finally:
                await session.rollback()


def snapshot_of_v3(intent: ExecutionIntentV3) -> IntentSnapshot:
    """The stored form of a v3 intent, as :func:`store._intent_snapshot` reads it."""
    plan = intent.plan
    inventory = intent.inventory
    return IntentSnapshot(
        intent_id=intent.intent_id,
        strategy=intent.strategy,
        account=intent.account,
        venue=intent.venue,
        symbol=intent.symbol,
        side=intent.side,
        max_quantity=intent.max_quantity,
        max_notional_krw=intent.max_notional_krw,
        limit_price_krw=intent.limit_price_krw,
        max_slippage_bps=intent.max_slippage_bps,
        position_at_authorization=inventory.position_at_authorization,
        min_position_after=inventory.min_position_after,
        max_position_after=inventory.max_position_after,
        expires_at=intent.expires_at,
        schema_version=3,
        plan_head_id=plan.plan_head_id,
        plan_version=plan.plan_version,
        plan_row_key=row_key_text(plan.row_key),
        plan_account_ref=plan.account_ref,
        plan_venue=plan.venue,
        plan_session=plan.session,
        plan_action=plan.action,
        invalidation_price_krw=plan.invalidation_price_krw,
    )


def snapshot_of_level_plan(
    intent: LevelPlanIntentV3 | LiveKisLevelPlanIntentV3 | AlpacaPaperLevelPlanIntentV3,
) -> IntentSnapshot:
    """The stored form of a level plan v3 intent, as :func:`store._intent_snapshot`
    reads it (``plan_head_id``, ``plan_row_key`` and ``plan_action`` stay ``None``).
    """
    binding = intent.level_plan
    inventory = intent.inventory
    return IntentSnapshot(
        intent_id=intent.intent_id,
        strategy=intent.strategy,
        account=intent.account,
        venue=intent.venue,
        symbol=intent.symbol,
        side=intent.side,
        max_quantity=intent.max_quantity,
        max_notional_krw=intent.max_notional_krw,
        limit_price_krw=intent.limit_price_krw,
        max_slippage_bps=intent.max_slippage_bps,
        position_at_authorization=inventory.position_at_authorization,
        min_position_after=inventory.min_position_after,
        max_position_after=inventory.max_position_after,
        expires_at=intent.expires_at,
        schema_version=3,
        plan_version=binding.plan_version,
        plan_account_ref=binding.account_ref,
        plan_venue=binding.venue,
        plan_session=binding.session,
        invalidation_price_krw=binding.invalidation_price_krw,
        level_plan_id=binding.plan_id,
        level_plan_batch_id=binding.batch_id,
        scoring_run_id=binding.scoring_run_id,
        level_plan_side=binding.side,
        level_plan_leg=binding.leg
        if isinstance(intent, (LiveKisLevelPlanIntentV3, AlpacaPaperLevelPlanIntentV3))
        else None,
        level_plan_delivery=(
            binding.delivery
            if isinstance(
                intent, (LiveKisLevelPlanIntentV3, AlpacaPaperLevelPlanIntentV3)
            )
            else None
        ),
    )


def snapshot_of_level_plan_reduce(intent: LevelPlanReduceIntentV3) -> IntentSnapshot:
    """The stored form of a level plan *reduce* v3 intent (hk 8063).

    Same shape as :func:`snapshot_of_level_plan`, a sell with no invalidation price and
    the leg and delivery the binding names.
    """
    binding = intent.level_plan
    inventory = intent.inventory
    return IntentSnapshot(
        intent_id=intent.intent_id,
        strategy=intent.strategy,
        account=intent.account,
        venue=intent.venue,
        symbol=intent.symbol,
        side=intent.side,
        max_quantity=intent.max_quantity,
        max_notional_krw=intent.max_notional_krw,
        limit_price_krw=intent.limit_price_krw,
        max_slippage_bps=intent.max_slippage_bps,
        position_at_authorization=inventory.position_at_authorization,
        min_position_after=inventory.min_position_after,
        max_position_after=inventory.max_position_after,
        expires_at=intent.expires_at,
        schema_version=3,
        plan_version=binding.plan_version,
        plan_account_ref=binding.account_ref,
        plan_venue=binding.venue,
        plan_session=binding.session,
        level_plan_id=binding.plan_id,
        level_plan_batch_id=binding.batch_id,
        scoring_run_id=binding.scoring_run_id,
        level_plan_side=binding.side,
        level_plan_leg=binding.leg,
        level_plan_delivery=binding.delivery,
    )


def snapshot_of_upbit_level_plan(intent: UpbitLevelPlanIntentV3) -> IntentSnapshot:
    """The decimal Upbit plan intent as the journal reads it."""
    binding = intent.level_plan
    inventory = intent.inventory
    return IntentSnapshot(
        intent_id=intent.intent_id,
        strategy=intent.strategy,
        account=intent.account,
        venue=intent.venue,
        symbol=intent.symbol,
        side=intent.side,
        max_quantity=0,
        max_notional_krw=intent.max_notional_krw,
        limit_price_krw=intent.limit_price_krw,
        max_slippage_bps=intent.max_slippage_bps,
        position_at_authorization=0,
        min_position_after=0,
        max_position_after=0,
        expires_at=intent.expires_at,
        schema_version=3,
        execution_mode="live",
        decision_ref=intent.decision_ref,
        max_quantity_decimal=Decimal(intent.max_quantity_decimal),
        cap_remaining_quantity_decimal=(
            Decimal(intent.cap_remaining_quantity_decimal)
            if intent.cap_remaining_quantity_decimal is not None
            else None
        ),
        position_at_authorization_decimal=Decimal(inventory.position_at_authorization),
        min_position_after_decimal=Decimal(inventory.min_position_after),
        max_position_after_decimal=Decimal(inventory.max_position_after),
        plan_version=binding.plan_version,
        plan_account_ref=binding.account_ref,
        plan_venue=binding.venue,
        plan_session=binding.session,
        invalidation_price_krw=binding.invalidation_price_krw,
        level_plan_id=binding.plan_id,
        level_plan_batch_id=binding.batch_id,
        scoring_run_id=binding.scoring_run_id,
        level_plan_side=binding.side,
        level_plan_leg=binding.leg,
        level_plan_delivery=binding.delivery,
    )

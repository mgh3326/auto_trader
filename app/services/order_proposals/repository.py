"""Internal repository for order_proposals (ROB-816).

INTERNAL ONLY. Imported solely by app/services/order_proposals/service.py
(enforced by tests/services/order_proposals/test_no_repository_imports.py).
Never commits — the caller owns the transaction.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import TIMESTAMP, Text, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models.funding_advisory import (
    FundingAdvisory,
    FundingAdvisoryProposalLink,
)
from app.models.order_proposals import (
    OrderProposal,
    OrderProposalApprovalBatch,
    OrderProposalApprovalBatchMember,
    OrderProposalApprovalDispatchAttempt,
    OrderProposalApprovalEvent,
    OrderProposalLossCutScope,
    OrderProposalRung,
)
from app.services.order_proposals.auto_approve_audit import (
    project_auto_approve_cap_observations,
)
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_EXIT_INTENT,
)
from app.services.order_proposals.defensive_ttl import DEFENSIVE_EXIT_INTENTS
from app.services.order_proposals.dispatch_contract import ApprovalDispatchState
from app.services.order_proposals.state_machine import (
    EVIDENCE_ACCEPTING_RUNG_STATES,
    PROPOSAL_TERMINAL_STATES,
)

logger = logging.getLogger(__name__)


def order_owner_clause():
    """Leave out rungs that only point at another order.

    A cancel/replace proposal records its target's broker order id on its own
    rung, so that id does not make the rung the order's owner.
    """
    return or_(
        OrderProposal.target_broker_order_id.is_(None),
        OrderProposalRung.broker_order_id.is_(None),
        OrderProposalRung.broker_order_id != OrderProposal.target_broker_order_id,
    )


class OrderProposalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_group(self, **cols: Any) -> OrderProposal:
        row = OrderProposal(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def insert_rung(self, **cols: Any) -> OrderProposalRung:
        row = OrderProposalRung(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def funding_advisory_exists(self, advisory_id: uuid.UUID) -> bool:
        stmt = select(FundingAdvisory.id).where(
            FundingAdvisory.advisory_id == advisory_id
        )
        return (await self._session.execute(stmt)).scalar_one_or_none() is not None

    async def get_funding_advisory_link(
        self, proposal_id: uuid.UUID
    ) -> FundingAdvisoryProposalLink | None:
        stmt = select(FundingAdvisoryProposalLink).where(
            FundingAdvisoryProposalLink.proposal_id == proposal_id
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def insert_funding_advisory_link(
        self,
        *,
        advisory_id: uuid.UUID,
        proposal_id: uuid.UUID,
        linked_at: datetime,
    ) -> FundingAdvisoryProposalLink:
        row = FundingAdvisoryProposalLink(
            advisory_id=advisory_id,
            proposal_id=proposal_id,
            source_kind="order_proposal_create",
            linked_at=linked_at,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def insert_approval_dispatch_attempt(
        self, **cols: Any
    ) -> OrderProposalApprovalDispatchAttempt:
        row = OrderProposalApprovalDispatchAttempt(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def insert_approval_event(self, **cols: Any) -> OrderProposalApprovalEvent:
        row = OrderProposalApprovalEvent(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def get_approval_event(
        self,
        *,
        proposal_pk: int,
        ceremony_digest: str,
        step: str,
    ) -> OrderProposalApprovalEvent | None:
        stmt = select(OrderProposalApprovalEvent).where(
            OrderProposalApprovalEvent.proposal_pk == proposal_pk,
            OrderProposalApprovalEvent.ceremony_digest == ceremony_digest,
            OrderProposalApprovalEvent.step == step,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_approval_events(
        self, proposal_pk: int
    ) -> list[OrderProposalApprovalEvent]:
        stmt = (
            select(OrderProposalApprovalEvent)
            .where(OrderProposalApprovalEvent.proposal_pk == proposal_pk)
            .order_by(
                OrderProposalApprovalEvent.observed_at, OrderProposalApprovalEvent.id
            )
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_loss_cut_scope(
        self, proposal_pk: int, *, for_update: bool = False
    ) -> OrderProposalLossCutScope | None:
        stmt = select(OrderProposalLossCutScope).where(
            OrderProposalLossCutScope.proposal_pk == proposal_pk
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def upsert_loss_cut_scope(self, **cols: Any) -> OrderProposalLossCutScope:
        proposal_pk = int(cols["proposal_pk"])
        row = await self.get_loss_cut_scope(proposal_pk, for_update=True)
        if row is None:
            row = OrderProposalLossCutScope(**cols)
            self._session.add(row)
        else:
            for key, value in cols.items():
                setattr(row, key, value)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def get_approval_dispatch_attempt(
        self, attempt_id: uuid.UUID, *, for_update: bool = False
    ) -> OrderProposalApprovalDispatchAttempt | None:
        stmt = select(OrderProposalApprovalDispatchAttempt).where(
            OrderProposalApprovalDispatchAttempt.attempt_id == attempt_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_group_by_proposal_id(
        self, proposal_id: uuid.UUID, *, for_update: bool = False
    ) -> OrderProposal | None:
        stmt = select(OrderProposal).where(OrderProposal.proposal_id == proposal_id)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_groups_by_proposal_prefix(
        self, proposal_prefix: str
    ) -> list[OrderProposal]:
        stmt = (
            select(OrderProposal)
            .where(cast(OrderProposal.proposal_id, Text).like(f"{proposal_prefix}%"))
            .order_by(OrderProposal.id.desc())
            .limit(2)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_rungs(self, proposal_pk: int) -> list[OrderProposalRung]:
        stmt = (
            select(OrderProposalRung)
            .where(OrderProposalRung.proposal_pk == proposal_pk)
            .order_by(OrderProposalRung.rung_index)
            .execution_options(populate_existing=True)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_auto_digest_groups(
        self, *, chat_id: str, message_id: int
    ) -> list[OrderProposal]:
        """Return every proposal whose auto notice lives in one digest message."""
        stmt = (
            select(OrderProposal)
            .where(
                OrderProposal.source_asof["auto_digest"]["chat_id"].astext
                == str(chat_id),
                OrderProposal.source_asof["auto_digest"]["message_id"].astext
                == str(int(message_id)),
            )
            .order_by(OrderProposal.id)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_recent_groups(
        self, *, limit: int, symbol: str | None, lifecycle_state: str | None
    ) -> list[OrderProposal]:
        stmt = select(OrderProposal).order_by(OrderProposal.id.desc()).limit(limit)
        if symbol:
            stmt = stmt.where(OrderProposal.symbol == symbol)
        if lifecycle_state:
            stmt = stmt.where(OrderProposal.lifecycle_state == lifecycle_state)
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_web_approval_card_rows(
        self, *, proposal_id: uuid.UUID | None = None, limit: int = 100
    ) -> list[tuple[OrderProposal, OrderProposalRung | None]]:
        """Load approval cards and all rung previews in one joined query.

        This is intentionally not an ORM relationship load: the /invest
        approval hub must stay bounded to one database query rather than grow
        one rung query per visible proposal.
        """
        group_ids = (
            select(OrderProposal.id)
            .where(OrderProposal.approval_dispatch_attempt_id.is_not(None))
            .order_by(OrderProposal.id.desc())
            .limit(limit)
        )
        if proposal_id is not None:
            group_ids = group_ids.where(OrderProposal.proposal_id == proposal_id)
        group_ids_subquery = group_ids.subquery()
        stmt = (
            select(OrderProposal, OrderProposalRung)
            .join(group_ids_subquery, group_ids_subquery.c.id == OrderProposal.id)
            .outerjoin(
                OrderProposalRung,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .order_by(OrderProposal.id.desc(), OrderProposalRung.rung_index.asc())
        )
        return list((await self._session.execute(stmt)).all())

    async def _auto_approved_rung_rows(
        self,
        *,
        account_mode: str,
        market: str,
        broker_account_id: str | None,
        start: datetime,
        end: datetime,
    ) -> list[tuple[Any, int, Any, Any, Any, Any, Any]]:
        """Fetch auto-approved rungs in a window, once, for every durable cap.

        Deliberately shared by ``auto_approved_notional_between`` (§40차 daily
        circuit breaker), ``auto_approved_parking_notional_between`` (§163차
        cumulative parking cap), and ``auto_approved_cash_funding_notional_between``
        (§S177 sell cap). Two hand-copied versions of this WHERE clause would be
        free to drift, and a drift on either stateful cap silently reopens it.
        """
        approved_at = cast(
            OrderProposal.source_asof["auto_approved"]["approved_at"].astext,
            TIMESTAMP(timezone=True),
        )
        stmt = (
            select(
                OrderProposal.source_asof,
                OrderProposalRung.rung_index,
                OrderProposalRung.quantity,
                OrderProposalRung.limit_price,
                OrderProposalRung.side,
                OrderProposal.symbol,
                OrderProposal.exit_intent,
            )
            .select_from(OrderProposal)
            .join(
                OrderProposalRung,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .where(
                OrderProposal.account_mode == account_mode,
                OrderProposal.market == market,
                approved_at >= start,
                approved_at < end,
                OrderProposal.source_asof.op("?")("auto_approved"),
                # §141차: cancel proposals became auto-approvable, and their
                # rungs carry the *target* order's quantity/limit price. Summing
                # those would charge the daily cap for an action that reduces
                # exposure and buys nothing -- and would do it twice for a
                # cancel of an order this same cap already paid for. `place` and
                # `replace` are still summed: a replace's rung IS the new
                # resting order, which is exactly what the cap meters. NULL
                # means `place` (the column is nullable), so the comparison has
                # to be NULL-safe.
                OrderProposal.action.is_distinct_from("cancel"),
            )
        )
        if broker_account_id is None:
            stmt = stmt.where(OrderProposal.broker_account_id.is_(None))
        else:
            stmt = stmt.where(OrderProposal.broker_account_id == broker_account_id)
        return list((await self._session.execute(stmt)).all())

    @staticmethod
    def _durable_cap_measure(
        source_asof: Any, rung_index: int, quantity: Any, limit_price: Any
    ) -> Decimal:
        """The vetted per-rung cap measure: booked amount, or stronger."""
        # The schema accepts historical nullable numbers.  Preserve the
        # previous SQL SUM semantics for such rows (NULL product contributes
        # no value) rather than inventing a value during this read.
        fallback = (
            Decimal(quantity) * Decimal(limit_price)
            if quantity is not None and limit_price is not None
            else Decimal("0")
        )
        observations = project_auto_approve_cap_observations(source_asof)
        observed_notionals = [
            Decimal(observation["notional"])
            for observation in observations
            if observation["rung_index"] == rung_index
        ]
        # Stored observations are supplemental evidence, never permission
        # to charge less than the booked amount.  The writer emits one per
        # rung; taking the maximum also preserves the stronger measure if a
        # legacy/manual repair left duplicates.
        return max([fallback, *observed_notionals])

    async def auto_approved_parking_notional_between(
        self,
        *,
        account_mode: str,
        market: str,
        broker_account_id: str | None,
        start: datetime,
        end: datetime,
        is_parking_symbol: Any,
    ) -> Decimal:
        """§163차 — durable sum of auto-approved parking BUY rungs in a window.

        This exists because the broker balance alone cannot see an
        accepted-but-unfilled order: ``KISAccount._filter_nonzero_holdings``
        keeps only rows with ``ovrs_cblc_qty > 0``, so a submitted parking buy
        that has not filled yet contributes nothing to the balance read. A
        cumulative cap measured from the balance alone would therefore re-meter
        the next proposal from zero and approve the same amount again.

        Buys only: a sell reduces parking exposure. ``is_parking_symbol`` is
        applied in Python with the same lenient normalizer the broker rows use,
        so SQL-side and Python-side symbol normalization cannot drift, and so a
        parking buy that was auto-approved under the *ordinary* gates (a small
        resting SGOV rung that never needed the raised cap) still counts -- it
        creates exactly the same real exposure.
        """
        total = Decimal("0")
        for (
            source_asof,
            rung_index,
            quantity,
            limit_price,
            side,
            symbol,
            _exit_intent,
        ) in await self._auto_approved_rung_rows(
            account_mode=account_mode,
            market=market,
            broker_account_id=broker_account_id,
            start=start,
            end=end,
        ):
            if side != "buy" or not is_parking_symbol(symbol):
                continue
            total += self._durable_cap_measure(
                source_asof, rung_index, quantity, limit_price
            )
        return total

    async def auto_approved_cash_funding_notional_between(
        self,
        *,
        account_mode: str,
        market: str,
        broker_account_id: str | None,
        start: datetime,
        end: datetime,
    ) -> Decimal:
        """§S177 — durable sum of auto-approved cash-funding SELL rungs.

        The stateful cap is intentionally scoped by durable exit intent, not by
        a current allowlist lookup: a later roster narrowing must not erase an
        already-approved same-day funding sale from the cap.  The common row
        fetcher keeps its account/day/action WHERE contract identical to the
        daily and parking readers.
        """
        total = Decimal("0")
        for (
            source_asof,
            rung_index,
            quantity,
            limit_price,
            side,
            _symbol,
            exit_intent,
        ) in await self._auto_approved_rung_rows(
            account_mode=account_mode,
            market=market,
            broker_account_id=broker_account_id,
            start=start,
            end=end,
        ):
            if side != "sell" or exit_intent != CASH_FUNDING_EXIT_INTENT:
                continue
            total += self._durable_cap_measure(
                source_asof, rung_index, quantity, limit_price
            )
        return total

    async def auto_approved_notional_between(
        self,
        *,
        account_mode: str,
        market: str,
        broker_account_id: str | None,
        start: datetime,
        end: datetime,
        is_daily_cap_exempt: Callable[[Any, int, Any], bool] | None = None,
    ) -> Decimal:
        """Sum durable cap measures for auto-approved rungs in a time window.

        Most rungs are metered at their booked ``limit_price × quantity``.
        §156 marketable profit-take sells are the deliberately narrower
        exception: their durable cap observation records the stricter
        ``max(limit_price, current_price) × quantity`` execution-price basis.
        Read that vetted observation when present so a subsequent dispatch
        cannot reopen the daily-cap gap; legacy/malformed/missing observations
        retain the historical limit-price fallback.
        """
        total = Decimal("0")
        for (
            source_asof,
            rung_index,
            quantity,
            limit_price,
            _side,
            symbol,
            _exit_intent,
        ) in await self._auto_approved_rung_rows(
            account_mode=account_mode,
            market=market,
            broker_account_id=broker_account_id,
            start=start,
            end=end,
        ):
            # §S170: this callback owns the exact parking-scope predicate and
            # the durable `expanded`-mode evidence. Keeping it at the shared
            # daily aggregation point excludes both the current decision and
            # later contribution reads without duplicating ticker matching.
            if is_daily_cap_exempt is not None and is_daily_cap_exempt(
                source_asof, rung_index, symbol
            ):
                continue
            total += self._durable_cap_measure(
                source_asof, rung_index, quantity, limit_price
            )
        return total

    async def list_groups_for_toss_auto_submission_freeze(
        self,
        *,
        broker_account_id: str | None,
    ) -> list[OrderProposal]:
        """Return one Toss account's auto groups for a same-day freeze."""
        stmt = select(OrderProposal).where(
            OrderProposal.account_mode == "toss_live",
            OrderProposal.source_asof.op("?")("auto_approved"),
        )
        if broker_account_id is None:
            stmt = stmt.where(OrderProposal.broker_account_id.is_(None))
        else:
            stmt = stmt.where(OrderProposal.broker_account_id == broker_account_id)
        return list((await self._session.execute(stmt)).scalars().all())

    async def acquire_auto_approve_lock(self, lock_key: str) -> None:
        """Serialize an auto-approval critical section until transaction commit."""
        await self._session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
        )

    async def try_acquire_watch_to_order_scope_lock(self, lock_key: str) -> bool:
        """Try to reserve one watch-to-order scope without waiting.

        This is deliberately a transaction-scoped *try* lock.  A watcher that
        loses the race must fail closed at its proposal boundary instead of
        waiting and re-running a stale read.
        """
        result = await self._session.execute(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
        )
        return bool(result.scalar_one())

    async def list_active_watch_to_order_scope_groups(
        self,
        *,
        symbol: str,
        market: str,
        account_mode: str,
        broker_account_id: str | None,
    ) -> list[OrderProposal]:
        """Return scope groups with at least one non-terminal rung.

        Group lifecycle is intentionally not the activity predicate: a
        supersession can leave a broker-resting rung in a group whose rollup
        lifecycle is already ``superseded``.  The public service seam reads all
        rungs for every returned group, including its terminal rungs, so a
        caller can make a fail-closed decision from the precise mixed state.
        """
        stmt = (
            select(OrderProposal)
            .join(
                OrderProposalRung,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .where(
                OrderProposal.symbol == symbol,
                OrderProposal.market == market,
                OrderProposal.account_mode == account_mode,
                OrderProposalRung.state.not_in(PROPOSAL_TERMINAL_STATES),
            )
            .order_by(OrderProposal.id)
            .distinct()
        )
        if broker_account_id is None:
            stmt = stmt.where(OrderProposal.broker_account_id.is_(None))
        else:
            stmt = stmt.where(OrderProposal.broker_account_id == broker_account_id)
        return list((await self._session.execute(stmt)).scalars().all())

    async def _find_rung_by_owned_order_evidence(
        self,
        *,
        correlation_id: str | None,
        broker_order_id: str,
        idempotency_key: str | None,
        states: frozenset[str] | None,
        account_mode: str | None,
    ) -> tuple[uuid.UUID, OrderProposalRung] | None:
        def evidence_query(
            column: Any,
            value: str,
            *,
            include_states: bool = True,
            null_order: bool = False,
        ):
            stmt = (
                select(OrderProposal.proposal_id, OrderProposalRung)
                .join(
                    OrderProposalRung,
                    OrderProposalRung.proposal_pk == OrderProposal.id,
                )
                .where(column == value)
            )
            if null_order:
                stmt = stmt.where(OrderProposalRung.broker_order_id.is_(None))
            if include_states and states is not None:
                stmt = stmt.where(OrderProposalRung.state.in_(states))
            if account_mode is not None:
                stmt = stmt.where(OrderProposal.account_mode == account_mode)
            return stmt

        owner_stmt = (
            evidence_query(OrderProposalRung.broker_order_id, broker_order_id)
            .where(order_owner_clause())
            .order_by(OrderProposalRung.id)
            .limit(1)
        )
        owner = (await self._session.execute(owner_stmt)).one_or_none()
        if owner is not None:
            return owner[0], owner[1]

        any_owner_stmt = (
            evidence_query(
                OrderProposalRung.broker_order_id,
                broker_order_id,
                include_states=False,
            )
            .where(order_owner_clause())
            .order_by(OrderProposalRung.id)
            .limit(1)
        )
        if (await self._session.execute(any_owner_stmt)).one_or_none() is not None:
            return None

        pointing_stmt = (
            evidence_query(OrderProposalRung.broker_order_id, broker_order_id)
            .order_by(OrderProposalRung.id)
            .limit(1)
        )
        pointing = (await self._session.execute(pointing_stmt)).one_or_none()
        if pointing is not None:
            return pointing[0], pointing[1]

        for column, value in (
            (OrderProposalRung.idempotency_key, idempotency_key),
            (OrderProposalRung.correlation_id, correlation_id),
        ):
            if value is None:
                continue
            stmt = (
                evidence_query(column, value, null_order=True)
                .order_by(OrderProposalRung.id)
                .limit(2)
            )
            rows = list((await self._session.execute(stmt)).all())
            if not rows:
                continue
            if len(rows) == 1:
                return rows[0][0], rows[0][1]
            logger.warning(
                "order evidence fallback ambiguous: broker_order_id=%s matches=%s",
                broker_order_id,
                len(rows),
            )
            return None
        return None

    async def find_rung_by_evidence(
        self,
        *,
        correlation_id: str | None,
        broker_order_id: str | None,
        idempotency_key: str | None = None,
        states: frozenset[str] | None = None,
        account_mode: str | None = None,
        order_owners_only: bool = False,
        broker_order_owner_gate: bool = False,
    ) -> tuple[uuid.UUID, OrderProposalRung] | None:
        """Locate a rung by broker or client-order evidence.

        ``states``, when given, restricts the match to rungs currently in one of
        those states. Reconcile passes the evidence-accepting (non-terminal) set
        so that re-delivered evidence for an already-terminal rung simply finds
        nothing (a safe no-op) instead of matching a rung the state machine can
        no longer transition — see OrderProposalsService.record_fill_evidence.
        """
        if broker_order_id is not None and broker_order_owner_gate:
            return await self._find_rung_by_owned_order_evidence(
                correlation_id=correlation_id,
                broker_order_id=broker_order_id,
                idempotency_key=idempotency_key,
                states=states,
                account_mode=account_mode,
            )
        evidence = (
            (OrderProposalRung.broker_order_id, broker_order_id),
            (OrderProposalRung.idempotency_key, idempotency_key),
            (OrderProposalRung.correlation_id, correlation_id),
        )
        for column, value in evidence:
            if value is None:
                continue
            stmt = (
                select(OrderProposal.proposal_id, OrderProposalRung)
                .join(
                    OrderProposalRung,
                    OrderProposalRung.proposal_pk == OrderProposal.id,
                )
                .where(column == value)
            )
            if states is not None:
                stmt = stmt.where(OrderProposalRung.state.in_(states))
            if account_mode is not None:
                stmt = stmt.where(OrderProposal.account_mode == account_mode)
            if order_owners_only:
                stmt = stmt.where(order_owner_clause())
            stmt = stmt.order_by(OrderProposalRung.id).limit(1)
            row = (await self._session.execute(stmt)).one_or_none()
            if row is not None:
                return row[0], row[1]
        return None

    # Mirrors service.py's ``_APPROVAL_TERMINAL_GROUP_STATES`` (kept local to
    # avoid the repository importing from the service module it is imported
    # by -- see the module docstring's "INTERNAL ONLY" note). A group in one of
    # these lifecycle_states has already resolved (or been resolved manually)
    # and must not be re-swept just because ``valid_until`` also passed.
    _EXPIRY_TERMINAL_GROUP_STATES = frozenset(
        {"terminal", "rejected", "expired", "voided", "superseded"}
    )

    async def list_expiry_candidates(
        self,
        *,
        now: datetime,
        lifecycle_states: frozenset[str] | None = None,
    ) -> list[uuid.UUID]:
        """Return proposal_ids for non-terminal groups whose valid_until passed.

        ROB-897 cause (1): ``expire_if_needed`` only ever ran from the Telegram
        approval callback, so a proposal nobody tapped stayed
        ``proposed``/``needs_reconfirm`` forever past its deadline. This is the
        candidate finder for the batch sweeper (``OrderProposalsService.sweep_expired``).
        ``lifecycle_states`` (#1112 night sweep) narrows the scan further; it
        can never widen it past the non-terminal filter.
        """
        stmt = (
            select(OrderProposal.proposal_id)
            .where(
                OrderProposal.valid_until.is_not(None),
                OrderProposal.valid_until <= now,
                OrderProposal.lifecycle_state.not_in(
                    self._EXPIRY_TERMINAL_GROUP_STATES
                ),
            )
            .order_by(OrderProposal.id)
        )
        if lifecycle_states is not None:
            stmt = stmt.where(OrderProposal.lifecycle_state.in_(lifecycle_states))
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_active_side_groups(
        self, *, market: str, side: str, symbol: str | None
    ) -> list[OrderProposal]:
        """#1112 — every non-terminal group of one market/side. Unbounded.

        The 7-D "one active buy per symbol" count must see every blocker; a
        paged read would silently undercount exactly the stale rows this
        exists to surface. A group counts when its lifecycle is non-terminal
        OR any of its rungs is still non-terminal: supersession only retires
        still-local rungs, so a ``superseded`` group can keep a broker-live
        (``acked``/``resting``) buy that must keep blocking.
        """
        live_rung_groups = select(OrderProposalRung.proposal_pk).where(
            OrderProposalRung.state.not_in(PROPOSAL_TERMINAL_STATES)
        )
        stmt = (
            select(OrderProposal)
            .where(
                OrderProposal.market == market,
                OrderProposal.side == side,
                or_(
                    OrderProposal.lifecycle_state.not_in(
                        self._EXPIRY_TERMINAL_GROUP_STATES
                    ),
                    OrderProposal.id.in_(live_rung_groups),
                ),
            )
            .order_by(OrderProposal.id)
        )
        if symbol:
            stmt = stmt.where(OrderProposal.symbol == symbol)
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_rungs_by_void_reasons(
        self,
        *,
        market: str,
        side: str,
        void_reasons: frozenset[str],
        since: datetime,
        symbol: str | None,
    ) -> list[tuple[OrderProposal, OrderProposalRung]]:
        """#1112 — rungs recently closed by the night sweep or by inference."""
        stmt = (
            select(OrderProposal, OrderProposalRung)
            .join(OrderProposalRung, OrderProposalRung.proposal_pk == OrderProposal.id)
            .where(
                OrderProposal.market == market,
                OrderProposalRung.side == side,
                OrderProposalRung.void_reason.in_(void_reasons),
                OrderProposalRung.updated_at >= since,
            )
            .order_by(OrderProposalRung.id)
        )
        if symbol:
            stmt = stmt.where(OrderProposal.symbol == symbol)
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]

    # ROB-929: expired/voided defensive (loss_cut/defensive_trim) proposal
    # handoff surface. Mirrors ``_EXPIRY_TERMINAL_GROUP_STATES`` above -- once a
    # group resolves to expired/voided it must not be re-swept, but it IS the
    # set this handoff reads from (the opposite of the sweep's candidate set).
    _DEFENSIVE_HANDOFF_TERMINAL_STATES = frozenset({"expired", "voided"})

    async def list_expired_defensive_candidates(
        self, *, since: datetime, market: str | None
    ) -> list[OrderProposal]:
        stmt = (
            select(OrderProposal)
            .where(
                OrderProposal.exit_intent.in_(DEFENSIVE_EXIT_INTENTS),
                OrderProposal.lifecycle_state.in_(
                    self._DEFENSIVE_HANDOFF_TERMINAL_STATES
                ),
                OrderProposal.updated_at >= since,
            )
            .order_by(OrderProposal.updated_at.desc())
        )
        if market is not None:
            stmt = stmt.where(OrderProposal.market == market)
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_active_symbol_sides(
        self, pairs: list[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Return the (symbol, side) pairs among ``pairs`` with a still-active
        (non-terminal) proposal -- used to suppress handoff noise for symbols
        that already have a live re-proposal in flight."""
        if not pairs:
            return set()
        conditions = [
            (OrderProposal.symbol == symbol) & (OrderProposal.side == side)
            for symbol, side in pairs
        ]
        stmt = select(OrderProposal.symbol, OrderProposal.side).where(
            or_(*conditions),
            OrderProposal.lifecycle_state.not_in(self._EXPIRY_TERMINAL_GROUP_STATES),
        )
        rows = (await self._session.execute(stmt)).all()
        return {(row[0], row[1]) for row in rows}

    async def list_local_stale_candidates(
        self,
    ) -> list[tuple[uuid.UUID, OrderProposalRung]]:
        stmt = (
            select(OrderProposal.proposal_id, OrderProposalRung)
            .join(
                OrderProposalRung,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .where(
                OrderProposalRung.state == "pending_approval",
                OrderProposalRung.broker_order_id.is_(None),
            )
            .order_by(OrderProposalRung.id)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]

    # ROB-1284: rung-driven, deliberately UNBOUNDED. Every other path that can
    # surface these rungs pages by proposal recency and therefore undercounts
    # them (order_proposal_list clamps to 200 proposals; the reconcile candidate
    # scans clamp to 100 ledger rows). The phantom-resting population is defined
    # by rung state, not by recency, so neither a limit nor a time window may be
    # applied here -- a truncated answer to "what is still broker-live?" is the
    # bug, not a performance tuning knob. Bounded in practice by the index on
    # order_proposal_rungs.state.
    async def list_evidence_accepting_rungs(
        self,
    ) -> list[tuple[OrderProposal, OrderProposalRung]]:
        stmt = (
            select(OrderProposal, OrderProposalRung)
            .join(
                OrderProposalRung,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .where(OrderProposalRung.state.in_(EVIDENCE_ACCEPTING_RUNG_STATES))
            .order_by(OrderProposalRung.id)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]

    async def update_group(self, group: OrderProposal, **fields: Any) -> OrderProposal:
        for k, v in fields.items():
            setattr(group, k, v)
        await self._session.flush()
        return group

    async def update_rung(
        self, rung: OrderProposalRung, **fields: Any
    ) -> OrderProposalRung:
        for k, v in fields.items():
            setattr(rung, k, v)
            if k == "updated_at":
                flag_modified(rung, k)
        await self._session.flush()
        return rung

    async def update_approval_dispatch_attempt(
        self, attempt: OrderProposalApprovalDispatchAttempt, **fields: Any
    ) -> OrderProposalApprovalDispatchAttempt:
        for key, value in fields.items():
            setattr(attempt, key, value)
        await self._session.flush()
        return attempt

    async def acquire_approval_batch_chat_lock(self, chat_id: str) -> None:
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(
                        f"order_proposals:approval_batch:{chat_id}", 0
                    )
                )
            )
        )

    async def get_open_approval_batch(
        self, *, chat_id: str, now: datetime, for_update: bool = False
    ) -> OrderProposalApprovalBatch | None:
        stmt = (
            select(OrderProposalApprovalBatch)
            .where(
                OrderProposalApprovalBatch.chat_id == chat_id,
                OrderProposalApprovalBatch.approval_nonce_used_at.is_(None),
                OrderProposalApprovalBatch.membership_frozen_at.is_(None),
                OrderProposalApprovalBatch.approval_dispatch_state
                == ApprovalDispatchState.PENDING.value,
                OrderProposalApprovalBatch.summary_dispatch_state == "idle",
                OrderProposalApprovalBatch.summary_message_id.is_(None),
                OrderProposalApprovalBatch.approval_dispatch_attempt_id.is_(None),
                OrderProposalApprovalBatch.membership_digest.is_(None),
                OrderProposalApprovalBatch.window_closes_at > now,
                OrderProposalApprovalBatch.expires_at > now,
            )
            .order_by(OrderProposalApprovalBatch.id.desc())
            .limit(1)
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def insert_approval_batch(self, **cols: Any) -> OrderProposalApprovalBatch:
        row = OrderProposalApprovalBatch(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def insert_approval_batch_member(
        self, **cols: Any
    ) -> OrderProposalApprovalBatchMember:
        row = OrderProposalApprovalBatchMember(**cols)
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def get_approval_batch_member_by_nonce(
        self, *, proposal_pk: int, approval_nonce: str
    ) -> OrderProposalApprovalBatchMember | None:
        stmt = select(OrderProposalApprovalBatchMember).where(
            OrderProposalApprovalBatchMember.proposal_pk == proposal_pk,
            OrderProposalApprovalBatchMember.approval_nonce_snapshot == approval_nonce,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_approval_batch_member_by_id(
        self, member_id: int, *, for_update: bool = False
    ) -> OrderProposalApprovalBatchMember | None:
        stmt = select(OrderProposalApprovalBatchMember).where(
            OrderProposalApprovalBatchMember.id == member_id
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_approval_batch_members(
        self, batch_pk: int
    ) -> list[OrderProposalApprovalBatchMember]:
        stmt = (
            select(OrderProposalApprovalBatchMember)
            .where(OrderProposalApprovalBatchMember.batch_pk == batch_pk)
            .order_by(
                OrderProposalApprovalBatchMember.added_at,
                OrderProposalApprovalBatchMember.id,
            )
            .execution_options(populate_existing=True)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_group_by_pk(
        self,
        proposal_pk: int,
        *,
        for_update: bool = False,
    ) -> OrderProposal | None:
        stmt = select(OrderProposal).where(OrderProposal.id == proposal_pk)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_approval_batch_by_id(
        self, batch_id: uuid.UUID, *, for_update: bool = False
    ) -> OrderProposalApprovalBatch | None:
        stmt = select(OrderProposalApprovalBatch).where(
            OrderProposalApprovalBatch.batch_id == batch_id
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def resolve_approval_batch_id_prefix(
        self, batch_short: str
    ) -> uuid.UUID | None:
        stmt = (
            select(OrderProposalApprovalBatch.batch_id)
            .where(
                cast(OrderProposalApprovalBatch.batch_id, Text).like(f"{batch_short}%")
            )
            .limit(2)
        )
        matches = list((await self._session.execute(stmt)).scalars().all())
        return matches[0] if len(matches) == 1 else None

    async def update_approval_batch(
        self, batch: OrderProposalApprovalBatch, **fields: Any
    ) -> OrderProposalApprovalBatch:
        for key, value in fields.items():
            setattr(batch, key, value)
        await self._session.flush()
        return batch

    async def update_approval_batch_member(
        self, member: OrderProposalApprovalBatchMember, **fields: Any
    ) -> OrderProposalApprovalBatchMember:
        for key, value in fields.items():
            setattr(member, key, value)
        await self._session.flush()
        return member

"""Alpaca paper E1 orders use the existing limit adapter and paper journal."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from app.core.timezone import trade_day_kst
from app.models.trading import InstrumentType
from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.alpaca_paper_ledger_service import (
    AlpacaPaperLedgerService,
    ApprovalProvenance,
)
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
    Refusal,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.level_plan_funding import (
    CashRead,
    CashUnknown,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    ALPACA_PAPER_ACCOUNT,
    LevelPlanRefused,
    submit_key,
)
from app.services.execution_intent_gateway.plan_binding import lock_plan_row
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    LedgerOrder,
    _order_number,
)
from app.services.level_plan_mock_executor.alpaca_adapter import (
    CASH_USD,
    SESSION_REGULAR,
    build_alpaca_paper_adapter,
)
from app.services.level_plan_mock_executor.journal import client_order_id
from app.services.mock_strategy.recorder import MockStrategyRecorder, OrderIntent
from app.services.mock_strategy.us_broker import PreDispatchRefusal

_UNCLAIMED_MIN_AGE = timedelta(minutes=1)


def intent_account_ref(paper_account_ref: str) -> str:
    return hashlib.sha256(paper_account_ref.encode()).hexdigest()


def broker_client_id(intent: IntentSnapshot) -> str:
    assert intent.level_plan_id is not None and intent.plan_version is not None
    return client_order_id(
        ALPACA_PAPER_ACCOUNT,
        intent.level_plan_id,
        intent.plan_version,
        intent.level_plan_leg or "entry",
        1,
        account_ref=f"e1:{intent.plan_account_ref}:{intent.intent_id}",
    )


@asynccontextmanager
async def paper_adapter(*, read_only: bool):
    adapter = await build_alpaca_paper_adapter(
        confirm=not read_only, read_only=read_only
    )
    try:
        yield adapter
    finally:
        await adapter.aclose()


def _unknown(reason: str) -> ForwardResult:
    return ForwardResult(False, None, {"reason": reason})


def _unsent(reason: str) -> ForwardResult:
    return ForwardResult(
        False,
        None,
        {"reason": reason},
        not_sent_reason=Refusal.LOWER_GUARD_REFUSED.value,
    )


def _resting_target(intent: IntentSnapshot) -> bool:
    return (
        intent.level_plan_leg == "target" and intent.level_plan_delivery == "pre_submit"
    )


class AlpacaPaperPath:
    def __init__(
        self,
        recorder: MockStrategyRecorder,
        *,
        adapter_factory=paper_adapter,
        session_factory=None,
        plan_source=None,
        clock=lambda: datetime.now(UTC),
    ):
        self._recorder = recorder
        self._adapter_factory = adapter_factory
        self._sessions = session_factory
        self._plan_source = plan_source
        self._clock = clock

    async def account_ref(self) -> str | None:
        try:
            async with self._adapter_factory(read_only=True) as adapter:
                return intent_account_ref(adapter.account_ref)
        except Exception:
            return None

    async def read(self) -> CashRead:
        try:
            async with self._adapter_factory(read_only=True) as adapter:
                power = await adapter.free_balance(CASH_USD)
                if not power.is_finite() or power < 0:
                    raise CashUnknown("cash_value_invalid")
                cents = int((power * 100).to_integral_value(rounding=ROUND_FLOOR))
                return CashRead(orderable_krw=cents, read_at=self._clock())
        except CashUnknown:
            raise
        except Exception as exc:
            raise CashUnknown("cash_read_failed") from exc

    async def owned(self, adapter: Any, strategy: str, symbol: str) -> tuple[int, int]:
        rows = await self._recorder.list_orders(
            venue=ALPACA_PAPER_ACCOUNT,
            account_ref=adapter.account_ref,
            strategy_id=strategy,
        )
        total = Decimal(0)
        reserved = Decimal(0)
        for row in rows:
            if row.symbol != symbol:
                continue
            if row.status in {"sending", "uncertain"}:
                raise LevelPlanRefused("prior_order_status_unknown")
            quantity = Decimal(row.meta.get("filled_qty", "0"))
            if (
                row.qty is None
                or not quantity.is_finite()
                or not 0 <= quantity <= row.qty
                or quantity != quantity.to_integral_value()
            ):
                raise LevelPlanRefused("sellable_unproven")
            total += quantity if row.side == "buy" else -quantity
            if (
                row.side == "sell"
                and not row.meta.get("terminal")
                and row.status != "planned"
            ):
                reserved += row.qty - quantity
        position = await adapter.service.get_position(symbol)
        if position is None or position.side != "long" or position.symbol != symbol:
            return 0, 0
        available = position.qty_available
        if (
            available is None
            or not available.is_finite()
            or not position.qty.is_finite()
        ):
            raise LevelPlanRefused("sellable_unproven")
        held = max(0, int(min(total, position.qty)))
        return held, max(0, min(held, int(min(total - reserved, available))))

    async def reduce_quantities(
        self, strategy: str, symbol: str, position: int | None, sellable: int | None
    ) -> tuple[int, int]:
        try:
            async with self._adapter_factory(read_only=True) as adapter:
                owned, available = await self.owned(adapter, strategy, symbol)
        except LevelPlanRefused:
            raise
        except Exception as exc:
            raise LevelPlanRefused("sellable_unproven") from exc
        held = owned if position is None else min(owned, position)
        proven = min(held, available)
        return held, proven if sellable is None else min(proven, sellable)

    @staticmethod
    def _matches(adapter: Any, intent: IntentSnapshot) -> bool:
        return intent_account_ref(adapter.account_ref) == intent.plan_account_ref

    async def submit(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ForwardResult:
        if request.idempotency_key != submit_key(intent.intent_id):
            return _unsent("child_key_mismatch")
        if intent.account != ALPACA_PAPER_ACCOUNT or intent.plan_session is None:
            return _unsent("plan_binding_invalid")
        cid = broker_client_id(intent)
        quantity = Decimal(request.quantity)
        price = Decimal(request.limit_price_krw) / 100
        target = _resting_target(intent)
        tif = "gtc" if target and intent.plan_session == SESSION_REGULAR else "day"
        past_claim = False
        try:
            async with self._adapter_factory(read_only=False) as adapter:
                if not self._matches(adapter, intent):
                    return _unsent("account_mismatch")
                async with self._recorder.account_lock(
                    venue=ALPACA_PAPER_ACCOUNT, account_ref=adapter.account_ref
                ):
                    previous = await self._recorder.get(cid)
                    if previous is not None and previous.status != "planned":
                        past_claim = True
                        return await self._lookup(adapter, intent, previous)
                    if intent.side == "sell":
                        _, available = await self.owned(
                            adapter, intent.strategy, intent.symbol
                        )
                        if available < quantity:
                            return _unsent("sellable_unproven")
                    if not target:
                        stop = None
                        if intent.level_plan_leg == "stop":
                            if self._plan_source is None:
                                return _unsent("plan_binding_invalid")
                            row = await self._plan_source.plan(intent.level_plan_id)
                            if (
                                row is None
                                or row.plan_version != intent.plan_version
                                or row.stop_price is None
                            ):
                                return _unsent("plan_binding_invalid")
                            stop = row.stop_price
                        quote = await adapter.quote(intent.symbol)
                        if intent.side == "buy" and (
                            quote.best_ask is None
                            or intent.invalidation_price_krw is None
                            or quote.best_ask * 100 <= intent.invalidation_price_krw
                            or quote.best_ask > price
                        ):
                            return _unsent("trigger_not_fired")
                        if intent.side == "sell" and (
                            quote.best_bid is None
                            or (stop is not None and quote.best_bid > stop)
                            or (stop is None and quote.best_bid < price)
                        ):
                            return _unsent("trigger_not_fired")
                    problem = await adapter.send_preflight(
                        intent.symbol,
                        intent.side,
                        quantity,
                        price,
                        cid,
                        plan_session=intent.plan_session,
                        resting_target=target,
                    )
                    if problem is not None:
                        return _unsent(problem)
                    await self._recorder.record(
                        OrderIntent(
                            strategy_id=intent.strategy,
                            venue=ALPACA_PAPER_ACCOUNT,
                            account_ref=adapter.account_ref,
                            episode_id=str(intent.intent_id),
                            symbol=intent.symbol,
                            side=intent.side,
                            qty=quantity,
                            notional=None,
                            client_order_id=cid,
                            exit_due_at=None,
                            meta={
                                "limit_price": str(price),
                                "time_in_force": tif,
                                "plan_version": intent.plan_version,
                                "intent_account_ref": intent.plan_account_ref,
                            },
                        )
                    )
                    if self._sessions is not None:
                        async with self._sessions() as session:
                            await AlpacaPaperLedgerService(session).record_plan(
                                client_order_id=cid,
                                lifecycle_correlation_id=str(intent.intent_id),
                                execution_symbol=intent.symbol,
                                execution_venue=ALPACA_PAPER_ACCOUNT,
                                execution_asset_class="equity_us",
                                instrument_type=InstrumentType.equity_us,
                                side=intent.side,
                                time_in_force=tif,
                                requested_qty=quantity,
                                requested_price=price,
                                provenance=ApprovalProvenance(
                                    strategy_key=intent.strategy
                                ),
                            )
                    past_claim = True
                    if not await self._recorder.claim(cid):
                        return _unknown("order_claim_unavailable")
                    try:
                        if self._clock() >= intent.expires_at:
                            raise PreDispatchRefusal("authorization expired")
                        evidence = await adapter.place_limit(
                            symbol=intent.symbol,
                            side=intent.side,
                            qty=quantity,
                            price=price,
                            client_order_id=cid,
                            confirm=True,
                            plan_session=intent.plan_session,
                            resting_target=target,
                        )
                    except PreDispatchRefusal:
                        await self._recorder.update(
                            cid, status="rejected", meta={"terminal": True}
                        )
                        return _unsent("pre_dispatch_refusal")
                    except Exception:
                        await self._recorder.update(cid, status="uncertain")
                        return _unknown("broker_outcome_unknown")
                    await self._save(
                        cid, evidence, symbol=intent.symbol, side=intent.side
                    )
                    return ForwardResult(True, evidence.broker_order_id, {})
        except Exception:
            if past_claim:
                raise
            return _unsent("paper_pre_dispatch_failed")

    async def recover_unclaimed(
        self, intent: IntentSnapshot, child: ChildSnapshot
    ) -> bool:
        """Fence a delayed sender under the same plan lock held across dispatch."""
        from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore

        if (
            self._sessions is None
            or child.state is not ChildState.SENDING
            or self._clock() - child.created_at < _UNCLAIMED_MIN_AGE
            or child.idempotency_key != submit_key(intent.intent_id)
            or intent.plan_account_ref is None
            or intent.plan_venue is None
        ):
            return False
        async with self._sessions() as session:
            await lock_plan_row(
                session, intent.plan_account_ref, intent.symbol, intent.plan_venue
            )
            row = await self._recorder.get(broker_client_id(intent))
            if row is not None and row.status != "planned":
                return False
            return await SqlAlchemyGatewayStore(self._sessions).finish(
                child.child_id,
                state=ChildState.NOT_SENT,
                broker_order_id=None,
                result={"reason": "paper_claim_missing"},
                now=self._clock(),
                refusal_reason=Refusal.LOWER_GUARD_REFUSED.value,
            )

    async def _save(self, cid: str, evidence: Any, *, symbol: str, side: str) -> None:
        from app.services.level_plan_mock_executor.runner import _leg_status

        previous = await self._recorder.get(cid)
        if previous is None:
            raise ValueError("missing claimed paper journal row")
        old_fills = {fill["fill_id"]: fill for fill in previous.meta.get("fills", [])}
        fills = []
        if evidence.filled_qty:
            ids = set()
            for fill in evidence.activities:
                if (
                    not fill.id
                    or fill.id in ids
                    or fill.side != side
                    or fill.symbol != symbol
                    or fill.qty is None
                    or fill.qty != fill.qty.to_integral_value()
                    or fill.price is None
                    or not fill.price.is_finite()
                    or fill.price <= 0
                    or fill.transaction_time is None
                    or fill.transaction_time.utcoffset() is None
                ):
                    raise ValueError("invalid paper fill activity")
                ids.add(fill.id)
                entry = {
                    "fill_id": fill.id,
                    "side": fill.side,
                    "qty": int(fill.qty),
                    "price": format(fill.price, "f"),
                    "filled_at": fill.transaction_time.isoformat(),
                }
                recorded = old_fills.get(fill.id)
                if recorded is not None and any(
                    recorded[key] != value for key, value in entry.items()
                ):
                    raise ValueError("paper fill identity changed")
                fills.append(
                    recorded or {**entry, "committed_at": self._clock().isoformat()}
                )
        if self._sessions is not None:
            async with self._sessions() as session:
                ledger = AlpacaPaperLedgerService(session)
                payload = {
                    "id": evidence.broker_order_id,
                    "status": evidence.status.lower(),
                    "filled_qty": str(evidence.filled_qty),
                    "filled_avg_price": str(evidence.price)
                    if evidence.price is not None
                    else None,
                }
                existing = await ledger.get_execution_by_client_order_id(cid)
                if evidence.status == "CANCELED":
                    await ledger.record_cancel(
                        cid, "confirmed", raw_response={"status": "canceled"}
                    )
                if existing is None:
                    await ledger.record_submit(cid, payload)
                else:
                    if existing.broker_order_id != evidence.broker_order_id:
                        raise ValueError("paper ledger order identity mismatch")
                    await ledger.record_status(cid, payload)

        await self._recorder.update(
            cid,
            status=_leg_status(evidence),
            broker_order_id=evidence.broker_order_id,
            meta={
                "filled_qty": str(evidence.filled_qty),
                "fills": fills,
                "terminal": evidence.terminal,
                "broker_status": evidence.status,
                "average_price": str(evidence.price)
                if evidence.price is not None
                else None,
            },
        )

    async def _lookup(
        self, adapter: Any, intent: IntentSnapshot, row: Any
    ) -> ForwardResult:
        from app.services.brokers.alpaca.exceptions import AlpacaPaperOrderNotFound

        if (
            row.episode_id != str(intent.intent_id)
            or row.account_ref != adapter.account_ref
            or row.strategy_id != intent.strategy
            or row.symbol != intent.symbol
            or row.side != intent.side
        ):
            return _unknown("journal_binding_mismatch")
        try:
            evidence = await adapter.evidence(
                symbol=row.symbol,
                side=row.side,
                qty=row.qty,
                price=Decimal(row.meta["limit_price"]),
                client_order_id=row.client_order_id,
                tif=row.meta["time_in_force"],
            )
        except AlpacaPaperOrderNotFound:
            checked = await self._recorder.confirm_alpaca_absence(
                row.client_order_id, account_ref=row.account_ref
            )
            if checked.meta.get("no_order_proven") is True:
                return _unknown("broker_confirmed_absent")
            raise
        if evidence.filled_qty < Decimal(row.meta.get("filled_qty", "0")):
            return _unknown("fill_evidence_regressed")
        await self._save(
            row.client_order_id, evidence, symbol=row.symbol, side=row.side
        )
        return ForwardResult(True, evidence.broker_order_id, {})

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult:
        return _unknown("amend_unsupported_for_account")

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult:
        cid = broker_client_id(intent)
        async with self._adapter_factory(read_only=False) as adapter:
            if not self._matches(adapter, intent):
                return _unknown("account_mismatch")
            async with self._recorder.account_lock(
                venue=ALPACA_PAPER_ACCOUNT, account_ref=adapter.account_ref
            ):
                row = await self._recorder.get(cid)
                if row is None or row.broker_order_id != broker_order_id:
                    return _unknown("order_identity_mismatch")
                observed = await self._lookup(adapter, intent, row)
                if not observed.accepted or observed.broker_order_id != broker_order_id:
                    return _unknown("order_identity_mismatch")
                current = await self._recorder.get(cid)
                if current is not None and current.meta.get("terminal") is True:
                    return ForwardResult(True, broker_order_id, {})
                await adapter.cancel(
                    symbol=intent.symbol, client_order_id=cid, confirm=True
                )
                await self._lookup(adapter, intent, row)
                current = await self._recorder.get(cid)
                if current is not None and current.meta.get("terminal") is True:
                    return ForwardResult(True, broker_order_id, {})
                return _unknown("cancel_unconfirmed")


def with_paper_order_id(child: ChildSnapshot, broker_id: str | None) -> ChildSnapshot:
    """Project recovered identity for decisions without rewriting submit replay."""
    if (
        child.action == "submit"
        and child.state in (ChildState.UNCERTAIN, ChildState.SENDING)
        and child.broker_order_id is None
        and broker_id
    ):
        return replace(child, broker_order_id=broker_id)
    return child


async def paper_cancel_children(
    session: Any, intent: IntentSnapshot, children: list[ChildSnapshot]
) -> list[ChildSnapshot]:
    """Expose only an account- and intent-bound ID already proven by lookup."""
    from sqlalchemy import select

    from app.models.mock_strategy import MockStrategyOrder

    row = await session.scalar(
        select(MockStrategyOrder).where(
            MockStrategyOrder.client_order_id == broker_client_id(intent),
            MockStrategyOrder.venue == ALPACA_PAPER_ACCOUNT,
            MockStrategyOrder.episode_id == str(intent.intent_id),
            MockStrategyOrder.strategy_id == intent.strategy,
            MockStrategyOrder.symbol == intent.symbol,
            MockStrategyOrder.side == intent.side,
        )
    )
    if row is None or intent_account_ref(row.account_ref) != intent.plan_account_ref:
        return children
    return [
        with_paper_order_id(child, row.broker_order_id)
        if child.idempotency_key == submit_key(intent.intent_id)
        else child
        for child in children
    ]


class AlpacaPaperEvidence:
    """Read committed evidence. Only the issuing POST enables recovery."""

    def __init__(self, path: AlpacaPaperPath, fallback: Any, *, refresh: bool = False):
        self.path = path
        self.fallback = fallback
        self._refresh = refresh

    @staticmethod
    def _bound(row: Any, intent: IntentSnapshot) -> bool:
        return (
            row is not None
            and row.venue == ALPACA_PAPER_ACCOUNT
            and row.episode_id == str(intent.intent_id)
            and intent_account_ref(row.account_ref) == intent.plan_account_ref
            and row.strategy_id == intent.strategy
            and row.symbol == intent.symbol
            and row.side == intent.side
        )

    async def read(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> LedgerEvidence:
        if intent.account != ALPACA_PAPER_ACCOUNT:
            return await self.fallback.read(intent, children)
        root = next(
            (
                c
                for c in children
                if c.action == "submit" and c.state not in NEVER_SENT_STATES
            ),
            None,
        )
        if root is None:
            return LedgerEvidence()
        cid = broker_client_id(intent)
        row = await self.path._recorder.get(cid, read_only=True)
        if row is None or row.status == "planned":
            if not self._refresh or not await self.path.recover_unclaimed(intent, root):
                return LedgerEvidence()
            return LedgerEvidence(
                {
                    root.idempotency_key: (
                        LedgerOrder(None, "rejected", "cancelled", 0, True),
                    )
                }
            )
        if not self._bound(row, intent):
            return LedgerEvidence()
        if self._refresh and not (
            row.meta.get("terminal") or row.meta.get("no_order_proven")
        ):
            async with self.path._adapter_factory(read_only=True) as adapter:
                if not self.path._matches(adapter, intent):
                    return LedgerEvidence()
                async with self.path._recorder.account_lock(
                    venue=ALPACA_PAPER_ACCOUNT, account_ref=adapter.account_ref
                ):
                    current = await self.path._recorder.get(cid)
                    if current is None or not self._bound(current, intent):
                        return LedgerEvidence()
                    if not (
                        current.meta.get("terminal")
                        or current.meta.get("no_order_proven")
                    ):
                        result = await self.path._lookup(adapter, intent, current)
                        if (
                            not result.accepted
                            and result.result.get("reason") != "broker_confirmed_absent"
                        ):
                            return LedgerEvidence()
                    row = await self.path._recorder.get(cid)
        if row is None or not self._bound(row, intent):
            return LedgerEvidence()
        filled = Decimal(row.meta.get("filled_qty", "0"))
        if not filled.is_finite() or filled != filled.to_integral_value():
            return LedgerEvidence()
        terminal = (
            row.meta.get("terminal") is True or row.meta.get("no_order_proven") is True
        )
        lifecycle = "cancelled" if terminal else "submitted"
        broker_id = row.broker_order_id
        if broker_id is None and row.meta.get("no_order_proven") is not True:
            return LedgerEvidence()
        order = LedgerOrder(
            broker_id,
            "accepted" if broker_id else "rejected",
            lifecycle,
            int(filled),
            broker_cancel_confirmed=terminal,
        )
        fills = (
            {(_order_number(broker_id), trade_day_kst(root.created_at)): int(filled)}
            if broker_id
            else {}
        )
        return LedgerEvidence({root.idempotency_key: (order,)}, fills, fills)

    async def read_fills(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> list[dict[str, Any]]:
        if intent.account != ALPACA_PAPER_ACCOUNT:
            return await self.fallback.read_fills(intent, children)
        if not any(
            child.action == "submit" and child.state not in NEVER_SENT_STATES
            for child in children
        ):
            return []
        row = await self.path._recorder.get(broker_client_id(intent), read_only=True)
        if row is None or row.broker_order_id is None or not self._bound(row, intent):
            return []
        filled = Decimal(row.meta["filled_qty"])
        if not filled.is_finite() or filled != filled.to_integral_value():
            return []
        fills = row.meta.get("fills", [])
        return [
            {
                "broker_order_id": row.broker_order_id,
                "cumulative_qty": int(filled),
                "fills": fills,
            }
        ]

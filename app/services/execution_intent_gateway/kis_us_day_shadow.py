"""KIS US day-market shadow admission and atomic journal writes."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.kis_us_day_shadow import (
    KisUsDayShadowChild,
    KisUsDayShadowIntent,
    KisUsDayShadowMandate,
)
from app.schemas.execution_intent import (
    ExecutionIntentV4,
    KisUsDayMandate,
    KisUsDaySubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.gateway import GatewayOutcome
from app.services.execution_intent_gateway.kis_us_day_shadow_forwarder import (
    shadow_submit,
)
from app.services.execution_intent_gateway.store import (
    MAX_INTENT_LIFETIME,
    IntentConflict,
    IntentNotStorable,
    lock_child_key,
)
from app.services.kis_us_daymarket_pilot.session import DayMarketWindow, current_window
from app.services.strategy_sleeves.store import (
    acquire_sleeve_lock,
    current_version,
    get_sleeve,
)


def _binding_reason(
    intent: ExecutionIntentV4, mandate: KisUsDayMandate, now: datetime
) -> str | None:
    if mandate.expires_at <= now:
        return "mandate_expired"
    if intent.expires_at <= now:
        return "authorization_expired"
    if (
        intent.mandate_id != mandate.mandate_id
        or intent.sleeve_id != mandate.sleeve_id
        or intent.strategy != mandate.strategy
        or intent.symbol not in mandate.allowed_symbols
        or intent.expires_at > mandate.expires_at
    ):
        return "mandate_scope_mismatch"
    if intent.max_notional_usd_cents > mandate.budget_usd_cents:
        return "notional_cap_exceeded"
    return None


def _submit_reason(
    intent: ExecutionIntentV4,
    mandate: KisUsDayMandate,
    request: KisUsDaySubmitChild,
    previous: list[KisUsDayShadowChild],
    window: DayMarketWindow | None,
    now: datetime,
) -> str | None:
    reason = _binding_reason(intent, mandate, now)
    if reason is not None:
        return reason
    if window is None or not window.contains(now):
        return "day_market_closed"
    price = request.limit_price_usd_cents
    reference = intent.limit_price_usd_cents
    if (
        abs(price - reference) * 10_000 > reference * mandate.price_band_bps
        or (intent.side == "buy" and price > reference)
        or (intent.side == "sell" and price < reference)
    ):
        return "price_outside_bound"

    quantity = request.quantity
    notional = quantity * price
    intent_quantity = quantity
    intent_notional = notional
    for child in previous:
        if child.result is None:
            continue
        cost = child.result["quantity"] * child.result["limit_price_usd_cents"]
        notional += cost
        if child.intent_id == intent.intent_id:
            intent_quantity += child.result["quantity"]
            intent_notional += cost
    if intent_quantity > intent.max_quantity:
        return "quantity_cap_exceeded"
    if (
        intent_notional > intent.max_notional_usd_cents
        or notional > mandate.budget_usd_cents
    ):
        return "notional_cap_exceeded"
    return None


def _outcome(row: KisUsDayShadowChild, *, replayed: bool = False) -> GatewayOutcome:
    return GatewayOutcome(
        status="shadowed" if row.status == "shadowed" else "refused",
        reason=row.reason,
        result=row.result,
        replayed=replayed,
    )


async def _is_shadow_sleeve(session: AsyncSession, sleeve_id: int) -> bool:
    sleeve = await get_sleeve(session, sleeve_id)
    if sleeve is None or (sleeve.account_mode, sleeve.market) != (
        "kis_live",
        "equity_us",
    ):
        return False
    version = await current_version(session, sleeve_id)
    return version is not None and version.state == "shadow"


class KisUsDayShadowPath:
    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        window_loader: Callable[
            [datetime], Awaitable[DayMarketWindow | None]
        ] = current_window,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self._window_loader = window_loader

    async def store_mandate(self, mandate: KisUsDayMandate) -> None:
        async with self._session_factory() as session:
            await acquire_sleeve_lock(session, mandate.sleeve_id)
            terms = mandate.model_dump(mode="json")
            stored = await session.get(KisUsDayShadowMandate, mandate.mandate_id)
            if stored is not None:
                if stored.terms != terms:
                    raise IntentConflict(
                        "shadow mandate ID already has different terms"
                    )
                return
            if mandate.expires_at <= self._clock() or not await _is_shadow_sleeve(
                session, mandate.sleeve_id
            ):
                raise IntentNotStorable(
                    "shadow mandate needs an unexpired KIS US shadow sleeve"
                )
            session.add(
                KisUsDayShadowMandate(
                    id=mandate.mandate_id, sleeve_id=mandate.sleeve_id, terms=terms
                )
            )
            await session.commit()

    async def store_intent(self, intent: ExecutionIntentV4) -> None:
        async with self._session_factory() as session:
            await acquire_sleeve_lock(session, intent.sleeve_id)
            terms = intent.model_dump(mode="json")
            stored = await session.get(KisUsDayShadowIntent, intent.intent_id)
            if stored is not None:
                if stored.terms != terms:
                    raise IntentConflict("shadow intent ID already has different terms")
                return
            row = await session.get(KisUsDayShadowMandate, intent.mandate_id)
            if row is None:
                raise IntentNotStorable("mandate_missing")
            mandate = KisUsDayMandate.model_validate(row.terms)
            now = self._clock()
            reason = _binding_reason(intent, mandate, now)
            if reason is not None:
                raise IntentNotStorable(reason)
            if intent.expires_at - now > MAX_INTENT_LIFETIME:
                raise IntentNotStorable("intent expiry is outside the allowed window")
            if not await _is_shadow_sleeve(session, intent.sleeve_id):
                raise IntentNotStorable("sleeve_not_shadow")
            session.add(
                KisUsDayShadowIntent(
                    id=intent.intent_id, mandate_id=intent.mandate_id, terms=terms
                )
            )
            await session.commit()

    async def read(self, key: str) -> GatewayOutcome | None:
        async with self._session_factory() as session:
            child = await session.get(KisUsDayShadowChild, key)
            return None if child is None else _outcome(child)

    async def handle(self, request: KisUsDaySubmitChild) -> GatewayOutcome:
        key = request.idempotency_key
        digest = contract_digest(request)
        async with self._session_factory() as session:
            existing = await session.get(KisUsDayShadowChild, key)
            if existing is not None:
                return self._replay(existing, digest)
            has_intent = (
                await session.get(KisUsDayShadowIntent, request.intent_id) is not None
            )
        window = await self._window_loader(self._clock()) if has_intent else None
        async with self._session_factory() as session:
            await lock_child_key(session, key)
            existing = await session.get(KisUsDayShadowChild, key)
            if existing is not None:
                return self._replay(existing, digest)
            if (
                await session.scalar(
                    select(ExecutionChildRequest.id).where(
                        ExecutionChildRequest.idempotency_key == key
                    )
                )
                is not None
            ):
                return GatewayOutcome(status="conflict")
            row = await session.get(KisUsDayShadowIntent, request.intent_id)
            if row is None:
                legacy = await session.get(ExecutionIntent, request.intent_id)
                reason = (
                    "intent_not_found"
                    if legacy is None
                    else "child_shape_invalid_for_account"
                )
                return GatewayOutcome(status="refused", reason=reason)
            intent = ExecutionIntentV4.model_validate(row.terms)
            await acquire_sleeve_lock(session, intent.sleeve_id)
            mandate_row = await session.get(KisUsDayShadowMandate, row.mandate_id)
            if mandate_row is None:
                return GatewayOutcome(status="refused", reason="mandate_missing")
            mandate = KisUsDayMandate.model_validate(mandate_row.terms)
            previous = list(
                await session.scalars(
                    select(KisUsDayShadowChild)
                    .join(KisUsDayShadowIntent)
                    .where(
                        KisUsDayShadowIntent.mandate_id == row.mandate_id,
                        KisUsDayShadowChild.status == "shadowed",
                    )
                )
            )
            sleeve_ok = await _is_shadow_sleeve(session, intent.sleeve_id)
            now = self._clock()
            reason = (
                _submit_reason(intent, mandate, request, previous, window, now)
                if sleeve_ok
                else "sleeve_not_shadow"
            )
            child = KisUsDayShadowChild(
                key=key,
                intent_id=intent.intent_id,
                digest=digest,
                status="shadowed" if reason is None else "refused",
                reason=reason,
                result=shadow_submit(intent, request) if reason is None else None,
                created_at=now,
            )
            session.add(child)
            outcome = _outcome(child)
            await session.commit()
            return outcome

    @staticmethod
    def _replay(row: KisUsDayShadowChild, digest: str) -> GatewayOutcome:
        if row.digest != digest:
            return GatewayOutcome(status="conflict")
        return _outcome(row, replayed=True)

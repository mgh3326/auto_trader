"""Shared execution-ledger fill ingest orchestration (fillwire P0).

Before this module the websocket monitor owned the whole post-upsert story:
commit the row, project the Upbit proposal rung, then decide whether the fill
still deserves a notification. The Go ``fillwire`` daemon writes through
``POST /trading/api/execution-ledger/fills/ingest`` instead of the DB, so that
story had to become callable from two places without being written twice.

Everything here is deliberately *hook-injectable*: ``websocket_monitor``
delegates with its own module-level ``AsyncSessionLocal`` /
``ExecutionLedgerRepository`` / ``OrderProposalsService`` /
``get_trade_notifier`` / ``fetch_fill_enrichment`` names so the monitor's
existing patch points keep working unchanged, while the HTTP route gets the
same behaviour from the defaults.

Invariants preserved from the monitor:

* the ledger commit is authoritative — downstream work is best-effort and a
  downstream failure never rolls back or re-inserts a committed fill;
* a duplicate row (``updated``/``unchanged``) suppresses the notification,
  except the Upbit small-fill proposal-rung recovery case;
* the Upbit proposal projection runs on its own committed session.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.core.db import AsyncSessionLocal
from app.monitoring.trade_notifier import get_trade_notifier
from app.schemas.execution_ledger import ExecutionLedgerUpsert
from app.services.execution_ledger.fill_intent_lookup import resolve_fill_intent
from app.services.execution_ledger.repository import (
    ExecutionLedgerRepository,
    UpsertStatus,
)
from app.services.fill_enrichment import fetch_fill_enrichment
from app.services.fill_notification import FillOrder, is_fill_notifiable
from app.services.order_proposals import OrderProposalsService
from app.services.trader_page.open_orders_cache import (
    invalidate_open_orders_cache,
)

logger = logging.getLogger(__name__)

#: Upsert statuses that mean "this fill was already durable" and therefore must
#: not raise a second notification.
DUPLICATE_STATUSES: frozenset[str] = frozenset({"updated", "unchanged"})


async def commit_fill(
    fill: ExecutionLedgerUpsert,
    *,
    session_factory: Callable[[], Any] | None = None,
    repository_cls: type[ExecutionLedgerRepository] | None = None,
) -> tuple[UpsertStatus, int]:
    """Durably upsert one fill through the repository and commit it.

    The websocket monitor uses this helper. The HTTP ingest route calls the
    same repository directly inside per-item savepoints; both paths therefore
    preserve the repository's ``(broker, account_mode, venue,
    broker_order_id, fill_seq)`` idempotency key.
    """
    factory = session_factory or AsyncSessionLocal
    repo_cls = repository_cls or ExecutionLedgerRepository
    async with factory() as db:
        status, row_id = await repo_cls(db).upsert_fill(fill)
        await db.commit()
    return status, row_id


async def project_upbit_proposal_fill(
    order_data: dict[str, Any],
    *,
    session_factory: Callable[[], Any] | None = None,
    proposals_service_cls: Any = None,
) -> bool:
    """Best-effort projection of committed Upbit evidence into one rung."""
    factory = session_factory or AsyncSessionLocal
    service_cls = proposals_service_cls or OrderProposalsService

    state = str(order_data.get("state") or "")
    terminal_state = {
        "trade": "partially_filled",
        "done": "filled",
    }.get(state)
    if terminal_state is None:
        return False

    broker_order_id = str(order_data.get("uuid") or "").strip() or None
    identifier = str(order_data.get("identifier") or "").strip() or None
    try:
        filled_qty = Decimal(str(order_data.get("executed_volume") or "0"))
        if filled_qty <= 0:
            logger.info(
                "Upbit proposal rung projection skipped: missing cumulative fill "
                "order_id=%s identifier=%s state=%s",
                broker_order_id,
                identifier,
                state,
            )
            return False
        async with factory() as db:
            rung = await service_cls(db).record_fill_evidence(
                idempotency_key=identifier,
                broker_order_id=broker_order_id,
                filled_qty=filled_qty,
                terminal_state=terminal_state,
                now=datetime.now(UTC),
                account_mode="upbit",
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - ledger commit remains authoritative
        logger.error(
            "Upbit proposal rung projection failed: order_id=%s identifier=%s "
            "state=%s error=%s",
            broker_order_id,
            identifier,
            state,
            exc,
            exc_info=True,
        )
        return False

    if rung is None:
        logger.info(
            "Upbit proposal rung projection found no matching proposal rung: "
            "order_id=%s identifier=%s state=%s",
            broker_order_id,
            identifier,
            state,
        )
        return False
    logger.info(
        "Upbit proposal rung projected: order_id=%s identifier=%s state=%s "
        "rung_state=%s cumulative_filled_qty=%s",
        broker_order_id,
        identifier,
        state,
        rung.state,
        filled_qty,
    )
    return True


async def send_fill_notification(
    order: FillOrder,
    *,
    correlation_id: str | None = None,
    proposal_rung_fill: bool = False,
    account_mode: str | None = None,
    notifier_factory: Callable[[], Any] | None = None,
    enrichment_fetcher: Callable[[FillOrder], Awaitable[Any]] | None = None,
) -> bool:
    """체결 알림: 통화 임계 → best-effort 보강 → TradeNotifier (fire-and-forget).

    Returns whether the notifier reported a delivered message, so the caller
    (the monitor) can keep owning its own forwarded-fill counters.
    """
    notifier = notifier_factory or get_trade_notifier
    fetch_enrichment = enrichment_fetcher or fetch_fill_enrichment

    if not proposal_rung_fill and not is_fill_notifiable(order):
        logger.info(
            "Fill notification skipped: below threshold symbol=%s amount=%s currency=%s",
            order.symbol,
            order.filled_amount,
            order.currency,
        )
        return False

    enrichment = None
    try:
        enrichment = await fetch_enrichment(order)
    except Exception:
        logger.warning(
            "Fill enrichment error (fail-open): symbol=%s",
            order.symbol,
            exc_info=True,
        )

    from app.core.portfolio_links import build_position_detail_url

    detail_url = build_position_detail_url(order.symbol, order.market_type)
    # Read-only and never raises: a failed lookup still sends, marked 조회 실패.
    intent = await resolve_fill_intent(
        broker_order_id=order.order_id,
        account_mode=account_mode,
        filled_at=order.filled_at,
    )

    logger.info(
        "Fill notification send start: correlation_id=%s symbol=%s account=%s amount=%s",
        correlation_id,
        order.symbol,
        order.account,
        order.filled_amount,
    )
    try:
        ok = await notifier().notify_fill(
            order,
            enrichment=enrichment,
            detail_url=detail_url,
            intent=intent,
        )
        if ok:
            logger.info(
                "Fill notification sent: correlation_id=%s symbol=%s result=success",
                correlation_id,
                order.symbol,
            )
            return True
        logger.warning(
            "Fill notification not delivered: correlation_id=%s symbol=%s",
            correlation_id,
            order.symbol,
        )
        return False
    except Exception as e:
        logger.error(
            "Fill notification error: correlation_id=%s symbol=%s error=%s",
            correlation_id,
            order.symbol,
            e,
            exc_info=True,
        )
        return False


async def mark_committed_kis_holdings_dirty(
    accepted: Sequence[tuple[ExecutionLedgerUpsert, str]],
) -> None:
    """Mark each affected live KIS market once after the ingest commit."""
    from app.services.trading_holdings_cache import mark_holdings_dirty
    from app.services.trading_holdings_source import HoldingsKey

    keys = {
        HoldingsKey("kis_live", "kr" if fill.instrument_type == "equity_kr" else "us")
        for fill, status in accepted
        if fill.broker == "kis"
        and fill.account_mode == "live"
        and fill.source == "websocket"
        and status in {"inserted", "updated"}
        and fill.instrument_type in {"equity_kr", "equity_us"}
    }

    async def mark(key: HoldingsKey) -> None:
        try:
            async with asyncio.timeout(1):
                await mark_holdings_dirty(key)
        except Exception:  # noqa: BLE001 - the committed fill stands
            logger.warning(
                "Post-commit holdings dirty mark failed: key=%s", key.redis_key
            )

    await asyncio.gather(*(mark(key) for key in keys))


async def on_fill_committed() -> None:
    """Default post-commit hook: drop the /trader open-orders snapshot.

    A newly committed fill can close or shrink a broker open order, so the
    operator page's snapshot must be re-read rather than served stale. The
    implementation is best-effort (in-process clear + Redis generation bump)
    and any failure is contained by the caller's fail-open wrapper — it can
    never roll back or delay the committed fill.
    """
    await invalidate_open_orders_cache()


@dataclass(frozen=True)
class DownstreamHooks:
    """Callables the post-upsert orchestration drives.

    The websocket monitor injects its own bound methods (so its counters and
    the existing test patch points keep working); the HTTP route leaves these
    ``None`` and gets the module-level implementations above.
    """

    project_upbit_proposal_fill: Callable[[dict[str, Any]], Awaitable[bool]] | None = (
        None
    )
    send_fill_notification: Callable[..., Awaitable[Any]] | None = None
    on_fill_committed: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class PostUpsertOutcome:
    proposal_rung_fill: bool
    notification_attempted: bool
    duplicate: bool


async def run_post_upsert_downstream(
    *,
    broker: str,
    upsert_status: UpsertStatus | str | None,
    fill_order: FillOrder | None,
    raw_event: dict[str, Any] | None,
    correlation_id: str | None = None,
    hooks: DownstreamHooks | None = None,
    account_mode: str | None = None,
) -> PostUpsertOutcome:
    """Run the shared post-upsert work for exactly one committed fill.

    ``upsert_status is None`` means "no ledger row was written" (the commit
    gate is off): that is not duplicate evidence, so the notification still
    fires — preserving the monitor's pre-existing behaviour.
    """
    hooks = hooks or DownstreamHooks()
    project = hooks.project_upbit_proposal_fill or project_upbit_proposal_fill
    notify = hooks.send_fill_notification or send_fill_notification
    committed_hook = hooks.on_fill_committed or on_fill_committed

    duplicate = upsert_status in DUPLICATE_STATUSES
    # Invalidation is narrower than notification suppression: only an exact
    # "unchanged" replay is safe to skip. A committed "updated" row means the
    # ledger evidence changed, and a no-row event still announces broker
    # activity — both can move open orders, so both bust the snapshot.
    if upsert_status != "unchanged":
        # A non-replay fill event can close broker open orders — drop the
        # /trader snapshot before any other downstream work so even an early
        # return never serves it stale.
        try:
            await committed_hook()
        except Exception:  # noqa: BLE001 - cache invalidation never breaks fills
            logger.warning(
                "post-commit open-orders cache invalidation failed: broker=%s "
                "correlation_id=%s",
                broker,
                correlation_id,
                exc_info=True,
            )
    proposal_rung_fill = False
    if broker == "upbit" and upsert_status is not None and raw_event is not None:
        proposal_rung_fill = await project(raw_event)

    if broker == "upbit":
        # A duplicate ledger row normally suppresses the alert, but a rung that
        # only projected on the *second* delivery would otherwise never be
        # announced for a sub-threshold fill. Large fills already alerted on
        # the first delivery, so they stay suppressed.
        recover_suppressed_small_alert = (
            duplicate
            and proposal_rung_fill
            and fill_order is not None
            and not is_fill_notifiable(fill_order)
        )
        should_notify = not duplicate or recover_suppressed_small_alert
    else:
        should_notify = not duplicate

    if not should_notify:
        logger.info(
            "Fill notification skipped for duplicate ledger row: broker=%s "
            "correlation_id=%s status=%s",
            broker,
            correlation_id,
            upsert_status,
        )
        return PostUpsertOutcome(
            proposal_rung_fill=proposal_rung_fill,
            notification_attempted=False,
            duplicate=duplicate,
        )

    if fill_order is None:
        # A producer that posts a fill without a replayable raw payload gets a
        # durable ledger row but no notification; say so instead of pretending.
        logger.info(
            "Fill notification skipped: no notifiable order context broker=%s "
            "correlation_id=%s",
            broker,
            correlation_id,
        )
        return PostUpsertOutcome(
            proposal_rung_fill=proposal_rung_fill,
            notification_attempted=False,
            duplicate=duplicate,
        )

    # account_mode is passed only when known, so existing notify callers keep
    # their exact keyword set.
    mode_kwargs: dict[str, Any] = (
        {"account_mode": account_mode} if account_mode is not None else {}
    )
    if broker == "upbit":
        await notify(fill_order, proposal_rung_fill=proposal_rung_fill, **mode_kwargs)
    else:
        await notify(fill_order, correlation_id=correlation_id, **mode_kwargs)
    return PostUpsertOutcome(
        proposal_rung_fill=proposal_rung_fill,
        notification_attempted=True,
        duplicate=duplicate,
    )

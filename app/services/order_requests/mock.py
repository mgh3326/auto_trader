"""hk 8471 — one send of an order request through an existing mock path.

``prepared_mock_send`` runs every gate and read-only preflight before the caller
writes anything, then yields a ``send`` that the caller runs at most once.
``send`` never raises: a failure that may have reached the broker is
``uncertain`` and is never sent again.

The KIS and Kiwoom paths are the services behind the public mock MCP tools, with
their own attribution, reservation and ledger rows; the same order on the same
day is still one order there. Broker modules are imported inside the functions,
so importing the order request service loads no order surface.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from app.services.order_requests.plan import PlanOrder
from app.services.order_requests.vocabulary import OrderRequestRefused

logger = logging.getLogger(__name__)

#: ``(outcome, detail)``; outcome is ``accepted`` | ``rejected`` | ``uncertain``.
MockResult = tuple[str, dict[str, Any]]
Send = Callable[[], Awaitable[MockResult]]

_ALPACA_VENUE = "alpaca_paper"


@asynccontextmanager
async def prepared_mock_send(
    account: str, order: PlanOrder, *, mock_ref: str, request_id: str
) -> AsyncIterator[Send]:
    """Gate and preflight ``account``; refusals are raised on entry."""
    if account == "kis_mock":
        prepared = _kis_mock(order, request_id)
    elif account == "kiwoom_mock":
        prepared = _kiwoom_kr(order)
    elif account == "kiwoom_mock_us":
        prepared = _kiwoom_us(order)
    elif account == "alpaca_paper":
        prepared = _alpaca_paper(order, mock_ref, request_id)
    else:
        raise OrderRequestRefused("account_not_allowed_for_market")
    async with prepared as send:
        yield send


def _closed(source: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Only our own closed fields: never a broker message or order number."""
    return {
        key: source[key]
        for key in keys
        if isinstance(source.get(key), (str, int, bool))
    }


def _disabled(missing: list[str]) -> OrderRequestRefused:
    return OrderRequestRefused(
        "mock_account_disabled", reason="missing:" + ",".join(missing)
    )


# --------------------------------------------------------------------- KIS ---


def classify_kis(result: Mapping[str, Any], disposition: str) -> MockResult:
    from app.services.level_plan_mock_executor.kis_adapter import PRE_SEND_REFUSALS

    detail = _closed(
        result,
        (
            "error_code",
            "status",
            "correlation_id",
            "ledger_id",
            "ledger_tracking_unavailable",
        ),
    )
    if result.get("success") is True:
        return "accepted", detail
    # ``not_created`` is the order service's own proof that no POST made an order.
    if (
        str(result.get("error_code") or "") in PRE_SEND_REFUSALS
        or disposition == "not_created"
    ):
        return "rejected", detail
    return "uncertain", detail


@asynccontextmanager
async def _kis_mock(order: PlanOrder, request_id: str) -> AsyncIterator[Send]:
    from app.core.config import validate_kis_mock_config

    missing = validate_kis_mock_config()
    if missing:
        raise _disabled(missing)

    async def send() -> MockResult:
        from app.mcp_server.tooling.order_execution import _place_order_impl
        from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker

        tracker = OrderSendOutcomeTracker()
        try:
            result = await _place_order_impl(
                symbol=order.symbol,
                side=order.side,  # type: ignore[arg-type]
                market="kr",
                order_type="limit",
                quantity=float(order.quantity),
                price=float(order.limit_price),
                dry_run=False,
                is_mock=True,
                reason=f"order_request {request_id} plan {order.plan_id}",
                strategy=order.strategy,
                reserve_mock_derived_idempotency=True,
                send_outcome=tracker,
            )
        except Exception as exc:  # noqa: BLE001 - classify, never resend
            logger.warning("order request kis_mock send: %s", type(exc).__name__)
            proven = tracker.disposition.value == "not_created"
            return (
                "rejected" if proven else "uncertain",
                {"error_class": type(exc).__name__},
            )
        return classify_kis(result, tracker.disposition.value)

    yield send


# ------------------------------------------------------------------ Kiwoom ---


def classify_kiwoom(response: Mapping[str, Any]) -> MockResult:
    from app.services.kiwoom_mock_place import broker_order_id_from

    detail = _closed(
        response,
        (
            "status",
            "error_code",
            "ledger_status",
            "ledger_id",
            "client_order_id",
            "correlation_id",
            "reconcile_required",
        ),
    )
    if (
        response.get("success") is True
        and response.get("ledger_status") == "accepted"
        and broker_order_id_from(dict(response)) is not None
    ):
        return "accepted", detail
    if response.get("ledger_status") == "rejected" or (
        response.get("status") == "not_submitted"
        and response.get("reconcile_required") is not True
    ):
        return "rejected", detail
    return "uncertain", detail


async def _run_kiwoom(call: Callable[[], Awaitable[dict[str, Any]]]) -> MockResult:
    try:
        response = await call()
    except Exception as exc:  # noqa: BLE001 - may have sent: never resend
        logger.warning("order request kiwoom_mock send: %s", type(exc).__name__)
        return "uncertain", {"error_class": type(exc).__name__}
    return classify_kiwoom(response)


@asynccontextmanager
async def _kiwoom_kr(order: PlanOrder) -> AsyncIterator[Send]:
    from app.core.config import validate_kiwoom_mock_config
    from app.services.brokers.kiwoom.validation import normalize_krx_symbol

    missing = validate_kiwoom_mock_config()
    if missing:
        raise _disabled(missing)
    try:
        symbol = normalize_krx_symbol(order.symbol)
    except ValueError as exc:
        raise OrderRequestRefused("mock_preflight_refused", reason="symbol") from exc

    async def send() -> MockResult:
        from app.services.kiwoom_mock_place import place_kiwoom_mock_order

        return await _run_kiwoom(
            lambda: place_kiwoom_mock_order(
                symbol=symbol,
                side=order.side,
                quantity=int(order.quantity),
                price=int(order.limit_price),
                exchange=None,
                dry_run=False,
                strategy=order.strategy,
            )
        )

    yield send


@asynccontextmanager
async def _kiwoom_us(order: PlanOrder) -> AsyncIterator[Send]:
    from app.core.config import validate_kiwoom_mock_us_config

    missing = validate_kiwoom_mock_us_config()
    if missing:
        raise _disabled(missing)

    async def send() -> MockResult:
        from app.services.kiwoom_mock_place import place_kiwoom_mock_us_order

        return await _run_kiwoom(
            lambda: place_kiwoom_mock_us_order(
                symbol=order.symbol,
                side=order.side,
                quantity=int(order.quantity),
                price=order.limit_price,
                trde_tp="00",
                market="us",
                dry_run=False,
                strategy=order.strategy,
            )
        )

    yield send


# ------------------------------------------------------------------ Alpaca ---


async def _alpaca_problem(service: Any, order: PlanOrder) -> str | None:
    """Read-only refusal reason of a paper buy, under the account lock."""
    from app.services.level_plan_mock_executor.alpaca_adapter import us_tick

    if order.limit_price % us_tick(order.limit_price) != 0:
        return "price_off_tick"
    asset = await service.get_asset(order.symbol)
    if (
        asset.status != "active"
        or not asset.tradable
        or asset.asset_class != "us_equity"
    ):
        return "asset_not_tradable"
    # Netting guard: a resting sell (another strategy's short or exit) on this
    # shared paper account would cross this buy.
    if await service.list_open_orders(symbol=order.symbol, side="sell"):
        return "opposite_open_order"
    if (await service.get_cash()).buying_power < order.notional:
        return "insufficient_buying_power"
    return None


@asynccontextmanager
async def _alpaca_paper(
    order: PlanOrder, mock_ref: str, request_id: str
) -> AsyncIterator[Send]:
    from app.services.level_plan_mock_executor.alpaca_adapter import account_ref_of
    from app.services.mock_strategy.recorder import MockStrategyRecorder
    from app.services.mock_strategy.us_broker import PreDispatchRefusal, UsPaperBroker

    if order.side != "buy":
        raise OrderRequestRefused("plan_side_not_supported", reason=order.side)
    try:
        broker = UsPaperBroker()  # env gates, paper URL, expected account
    except PreDispatchRefusal as exc:
        raise OrderRequestRefused("mock_account_disabled", reason=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - configuration errors: type only
        raise OrderRequestRefused(
            "mock_account_disabled", reason=type(exc).__name__
        ) from exc
    try:
        account = await broker.service.get_account()
    except Exception as exc:  # noqa: BLE001
        raise OrderRequestRefused(
            "mock_preflight_refused", reason="broker_read_failed"
        ) from exc
    if (
        account.status != "ACTIVE"
        or not {"trading_blocked", "account_blocked"} <= account.model_fields_set
        or account.trading_blocked
        or account.account_blocked
    ):
        raise OrderRequestRefused(
            "mock_preflight_refused", reason="paper_account_not_active"
        )
    recorder = MockStrategyRecorder()
    account_ref = account_ref_of(account.id)
    entered = False
    try:
        async with recorder.account_lock(venue=_ALPACA_VENUE, account_ref=account_ref):
            entered = True
            try:
                problem = await _alpaca_problem(broker.service, order)
            except Exception as exc:  # noqa: BLE001
                problem = "broker_read_failed"
                logger.warning("order request alpaca preflight: %s", type(exc).__name__)
            if problem is not None:
                raise OrderRequestRefused("mock_preflight_refused", reason=problem)

            async def send() -> MockResult:
                return await _send_alpaca(
                    broker.service,
                    recorder,
                    order,
                    account_ref=account_ref,
                    mock_ref=mock_ref,
                    request_id=request_id,
                )

            yield send
    except ValueError as exc:
        if entered:
            raise
        raise OrderRequestRefused("mock_account_busy") from exc


async def _send_alpaca(
    service: Any,
    recorder: Any,
    order: PlanOrder,
    *,
    account_ref: str,
    mock_ref: str,
    request_id: str,
) -> MockResult:
    """Journal, claim, one paper limit DAY POST, then bind the echo."""
    from app.services.brokers.alpaca.schemas import OrderRequest
    from app.services.mock_strategy.recorder import OrderIntent

    detail: dict[str, Any] = {"client_order_id": mock_ref}
    try:
        await recorder.record(
            OrderIntent(
                strategy_id=order.strategy,
                venue=_ALPACA_VENUE,
                account_ref=account_ref,
                episode_id=mock_ref,
                symbol=order.symbol,
                side="buy",
                qty=order.quantity,
                notional=None,
                client_order_id=mock_ref,
                exit_due_at=None,
                meta={
                    "source": "order_request",
                    "request_id": request_id,
                    "plan_id": order.plan_id,
                    "plan_version": order.plan_version,
                    "batch_id": order.batch_id,
                    "scoring_run_id": order.scoring_run_id,
                    "rule_version": order.rule_version,
                    "limit_price": str(order.limit_price),
                },
            )
        )
        claimed = await recorder.claim(mock_ref)
    except Exception as exc:  # noqa: BLE001 - nothing was posted
        logger.warning("order request alpaca journal: %s", type(exc).__name__)
        return "rejected", {**detail, "reason": "journal_write_failed"}
    if not claimed:
        return "uncertain", {**detail, "reason": "already_claimed"}
    try:
        reply = await service.submit_order(
            OrderRequest(
                symbol=order.symbol,
                qty=order.quantity,
                side="buy",
                type="limit",
                time_in_force="day",
                limit_price=order.limit_price,
                client_order_id=mock_ref,
            )
        )
        if (
            reply.client_order_id != mock_ref
            or reply.symbol != order.symbol
            or reply.side != "buy"
            or not reply.id
        ):
            raise ValueError("order echo mismatch")
    except Exception as exc:  # noqa: BLE001 - the POST may have been accepted
        detail["error_class"] = type(exc).__name__
        await _journal_outcome(recorder, mock_ref, "uncertain", None, detail)
        return "uncertain", detail
    await _journal_outcome(recorder, mock_ref, "accepted", reply.id, detail)
    return "accepted", detail


async def _journal_outcome(
    recorder: Any,
    mock_ref: str,
    status: str,
    broker_order_id: str | None,
    detail: dict[str, Any],
) -> None:
    """A lost outcome write leaves the leg ``sending``: lookup-only afterwards."""
    try:
        await recorder.update(mock_ref, status=status, broker_order_id=broker_order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("order request alpaca outcome write: %s", type(exc).__name__)
        detail["journal_outcome_unrecorded"] = True

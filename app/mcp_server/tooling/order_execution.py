"""Order execution orchestrator.

Thin coordinator: validate -> execute -> record.
Business logic lives in order_validation and order_journal.
"""

from __future__ import annotations

import datetime
import hashlib
import inspect
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal
from typing import cast as typing_cast

import httpx

import app.services.brokers.upbit.client as upbit_service
from app.core.config import settings
from app.core.exceptions import describe_exception
from app.core.timezone import KST, now_kst
from app.mcp_server.caller_identity import get_caller_source
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tick_size import (
    adjust_tick_size_kr,
    get_tick_size_kr,
    is_krx_etp_security_type,
)
from app.mcp_server.tooling import order_approval
from app.mcp_server.tooling import order_validation as ov
from app.mcp_server.tooling.crypto_prevalidated_wire import PrevalidatedCryptoWire
from app.mcp_server.tooling.order_journal import (
    _append_journal_warning,
    _close_journals_on_sell,
    _create_trade_journal_for_buy,
    _link_journal_to_fill,
    _order_session_factory,
    _save_order_fill,
    _validate_buy_journal_requirements,
)
from app.mcp_server.tooling.order_validation import (
    DefensiveTrimContext,
    ScalpingExitContext,
    _check_balance_and_warn,
    _get_balance_for_order,
    _get_current_price_for_order,
    _get_holdings_for_order,
    _preview_order,
    _record_order_history,
    _resolve_buy_quantity,
    _resolve_scalping_exit_context,
    _validate_defensive_trim_preconditions,
    _validate_sell_side,
    evaluate_sector_concentration,
)
from app.mcp_server.tooling.shared import logger
from app.mcp_server.tooling.shared import (
    resolve_market_type as _resolve_market_type,
)
from app.mcp_server.tooling.shared import (
    to_float as _to_float,
)
from app.monitoring.execution_metrics import (
    account_kind_for_mode,
    execution_stage,
    record_execution_stage,
    record_stale_quote_block,
)
from app.monitoring.sentry import record_order_performance
from app.services.brokers.edge_client import (
    BrokerEdgeNotCreated,
    BrokerEdgeOutcomeUnknown,
    build_kis_mock_execution_command,
    build_kis_mock_us_execution_command,
    execute_kis_mock_command,
    get_kis_mock_edge_url,
)
from app.services.brokers.kis import KISClient
from app.services.brokers.kis.live_shadow_witness import (
    activate as activate_live_shadow_witness,
)
from app.services.brokers.kis.live_shadow_witness import (
    deactivate as deactivate_live_shadow_witness,
)
from app.services.brokers.kis.live_shadow_witness import (
    report_observation_failure,
    start_kis_live_shadow_witness,
)
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.brokers.kis.send_outcome import (
    OrderSendDisposition,
    OrderSendOutcomeTracker,
)
from app.services.crypto_trade_cooldown_service import CryptoTradeCooldownService
from app.services.kis_live_p2_dispatch import has_pilot_dispatch
from app.services.kis_mock_attribution import (
    KisMockAttribution,
    MissingAttribution,
    mark_signal_outcome,
    mint_correlation_id,
    record_signal,
    resolve_attribution,
)
from app.services.kr_symbol_universe_service import get_kr_security_type
from app.services.mechanical_loss_cut.plans import record_buy_exit_plan
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_EXIT_INTENT,
    parse_funding_target,
    resolve_cash_funding_exemption,
)
from app.services.order_proposals.parking_allowlist import parking_scope
from app.services.order_proposals.parking_sell_exemption import ParkingSellContext
from app.services.order_send_intent_service import (
    DuplicateOrderIntent,
    OrderSendIntentService,
)
from app.services.protected_quantity_service import (
    ProtectionStateUnavailable,
    attach_live_sell_lease_cleanup_warning,
    prepare_live_sell_lease,
    release_live_sell_lease_preserving_outcome,
)
from app.services.us_symbol_universe_service import get_us_exchange_by_symbol


def _coerce_report_item_uuid(value: str | None) -> uuid.UUID | None:
    """ROB-473 — parse a report_item_uuid string fail-open.

    Audit metadata only — a malformed value must never block the order, so a
    bad string resolves to None (no linkage) rather than raising.
    """
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


# Phase 2 strategy constants
CRYPTO_STOP_LOSS_PCT = 0.045
_MOCK_CRYPTO_ERROR = "crypto has no mock venue"
_E1_CLEANUP_TIMEOUT_SECONDS = 2.0
_E1_LEASE_CLEANUP_GRACE_SECONDS = 3.0
_E1_HISTORY_CLEANUP_GRACE_SECONDS = 1.0

# Crypto trade cooldown service singleton
_order_cooldown_service: CryptoTradeCooldownService | None = None


def _create_kis_client(*, is_mock: bool) -> KISClient:
    if is_mock:
        return KISClient(is_mock=True)
    return KISClient()


async def _call_kis(method: Any, *args: Any, is_mock: bool, **kwargs: Any) -> Any:
    kwargs.pop("is_mock", None)
    hook = kwargs.get("pre_send_hook")
    if hook is not None and not is_mock:
        try:
            parameters = inspect.signature(method).parameters.values()
            accepts_hook = any(
                p.name == "pre_send_hook" or p.kind is inspect.Parameter.VAR_KEYWORD
                for p in parameters
            )
        except (TypeError, ValueError):
            accepts_hook = True
        if not accepts_hook:
            # Compatibility with injected clients using the old protocol.
            # First-party clients recheck inside each transport attempt.
            await hook()
            kwargs.pop("pre_send_hook")
    if is_mock:
        return await method(*args, **kwargs, is_mock=True)
    return await method(*args, **kwargs)


def _get_crypto_trade_cooldown_service() -> CryptoTradeCooldownService:
    """Get or create the crypto trade cooldown service."""
    global _order_cooldown_service
    if _order_cooldown_service is None:
        _order_cooldown_service = CryptoTradeCooldownService()
    return _order_cooldown_service


def _calculate_date_range(days: int) -> tuple[str, str]:
    """Calculate the KST date range for an order lookup.

    KIS keys domestic history by KST date; for overseas history the KST date is
    never earlier than the US one, so the end bound covers both markets.
    """
    today = now_kst()
    start_date = (today - datetime.timedelta(days=days)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")
    return start_date, end_date


def _normalize_market_type_to_external(market_type: str) -> str:
    """Convert internal market_type to external contract values."""
    mapping = {
        "equity_kr": "kr",
        "equity_us": "us",
        "crypto": "crypto",
    }
    return mapping.get(market_type, market_type)


# ---------------------------------------------------------------------------
# Order execution (broker dispatch)
# ---------------------------------------------------------------------------


async def _execute_order(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    market_type: str,
    is_mock: bool = False,
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    send_outcome: OrderSendOutcomeTracker | None = None,
    idempotency_key: str | None = None,
    prevalidated_wire: PrevalidatedCryptoWire | None = None,
) -> dict[str, Any]:
    if market_type == "crypto":
        if is_mock:
            raise CallerInputError(_MOCK_CRYPTO_ERROR)
        return await _execute_crypto_order(
            symbol,
            side,
            order_type,
            quantity,
            price,
            identifier=identifier,
            pre_send_hook=pre_send_hook,
            prevalidated_wire=prevalidated_wire,
        )
    if market_type == "equity_kr":
        return await _execute_kr_order(
            symbol,
            side,
            order_type,
            quantity,
            price,
            is_mock=is_mock,
            pre_send_hook=pre_send_hook,
            send_outcome=send_outcome,
            idempotency_key=idempotency_key,
        )
    return await _execute_us_order(
        symbol,
        side,
        order_type,
        quantity,
        price,
        is_mock=is_mock,
        pre_send_hook=pre_send_hook,
        send_outcome=send_outcome,
        idempotency_key=idempotency_key,
    )


async def _execute_crypto_order(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    prevalidated_wire: PrevalidatedCryptoWire | None = None,
) -> dict[str, Any]:
    # hk 5441: a prevalidated wire is a limit order only, and is never adjusted.
    if prevalidated_wire is not None and order_type != "limit":
        raise ValueError("a prevalidated crypto wire is a limit order")
    if side == "buy":
        if order_type == "market":
            price_str = f"{price:.0f}" if price else "0"
            return await upbit_service.place_market_buy_order(
                symbol,
                price_str,
                identifier=identifier,
                pre_send_hook=pre_send_hook,
            )
        volume_str = f"{quantity:.8f}"
        adjusted_price = (
            upbit_service.adjust_price_to_upbit_unit(price)
            if prevalidated_wire is None
            else prevalidated_wire.checked_price(price=price, volume_str=volume_str)
        )
        return await upbit_service.place_buy_order(
            symbol,
            adjusted_price,
            volume_str,
            "limit",
            identifier=identifier,
            pre_send_hook=pre_send_hook,
        )

    holdings = await _get_holdings_for_order(symbol, "crypto")
    if not holdings:
        raise ValueError("No holdings found")

    volume = holdings["quantity"] if quantity is None else quantity
    volume_str = f"{volume:.8f}"
    if order_type == "market":
        return await upbit_service.place_market_sell_order(
            symbol,
            volume_str,
            identifier=identifier,
            pre_send_hook=pre_send_hook,
        )

    adjusted_price = (
        upbit_service.adjust_price_to_upbit_unit(price)
        if prevalidated_wire is None
        else prevalidated_wire.checked_price(price=price, volume_str=volume_str)
    )
    return await upbit_service.place_sell_order(
        symbol,
        volume_str,
        f"{adjusted_price}",
        identifier=identifier,
        pre_send_hook=pre_send_hook,
    )


async def _execute_kr_order(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    is_mock: bool = False,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    send_outcome: OrderSendOutcomeTracker | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    edge_url = get_kis_mock_edge_url() if is_mock else None
    # Keep the existing direct KIS path's construction order intact whenever
    # the opt-in URL is absent, while avoiding KIS credentials entirely on the
    # edge path.
    kis = _create_kis_client(is_mock=is_mock) if edge_url is None else None
    stock_code = symbol
    order_quantity = int(quantity) if quantity else 0
    order_price = int(price) if price else 0

    original_price = order_price if order_price else None
    if order_type == "limit" and order_price > 0:
        security_type: str | None = None
        try:
            security_type = await get_kr_security_type(symbol)
        except Exception as exc:  # noqa: BLE001 - retain established stock fallback
            logger.warning(
                "KR tick classification unavailable; using stock fallback: symbol=%s error=%s",
                symbol,
                type(exc).__name__,
            )
        tick_size = get_tick_size_kr(float(order_price), security_type)
        order_price = adjust_tick_size_kr(float(order_price), side, security_type)
        tick_rule = "etp" if is_krx_etp_security_type(security_type) else "stock"
        if security_type is None:
            tick_rule = "stock_fallback_unknown"

        if original_price is not None and order_price != original_price:
            logger.info(
                "KR limit order tick adjusted: symbol=%s side=%s original_price=%s tick_size=%s tick_rule=%s adjusted_price=%s",
                symbol,
                side,
                original_price,
                tick_size,
                tick_rule,
                order_price,
            )
        else:
            logger.debug(
                "KR limit order tick valid: symbol=%s side=%s price=%s tick_size=%s tick_rule=%s tick_adjusted=false",
                symbol,
                side,
                original_price,
                tick_size,
                tick_rule,
            )

    if edge_url is not None:
        command = build_kis_mock_execution_command(
            command_id=idempotency_key,
            side=side,
            stock_code=stock_code,
            quantity=order_quantity,
            price=order_price,
            order_type=order_type,
        )
        try:
            return await execute_kis_mock_command(
                base_url=edge_url,
                command=command,
                pre_send_hook=pre_send_hook,
                send_outcome=send_outcome,
            )
        except BrokerEdgeOutcomeUnknown as edge_exc:
            # A durable edge UNKNOWN has crossed a stronger boundary than a
            # Python-side timeout. Reuse the established order response shape:
            # no success claim, no retry invitation, and reconciliation required.
            raise OrderSendOutcomeUnknown(
                edge_exc,
                error_code="unknown_pending_reconcile",
                edge_error_code=edge_exc.error_code,
            ) from edge_exc
        except httpx.RequestError as edge_exc:
            raise OrderSendOutcomeUnknown(
                edge_exc,
                error_code="unknown_pending_reconcile",
                edge_error_code="edge_transport_error",
            ) from edge_exc

    assert kis is not None

    # The live observation wrapper preserves the original hook and counts sends.
    # Mock paths keep their original hook behavior.
    hook_kw = {"pre_send_hook": pre_send_hook} if pre_send_hook is not None else {}
    if send_outcome is not None:
        hook_kw["send_outcome"] = send_outcome
    witness = None
    if not is_mock:
        try:
            witness = start_kis_live_shadow_witness(
                command_id=idempotency_key,
                side=side,
                stock_code=stock_code,
                quantity=order_quantity,
                price=order_price,
                kis_order_code="00" if order_price != 0 else "01",
            )
        except Exception:  # Witness observation never changes broker authority.
            report_observation_failure("kis_live_witness_setup_failed")
    witness_token = activate_live_shadow_witness(witness)
    try:
        if side == "buy":
            result = await _call_kis(
                kis.order_korea_stock,
                stock_code=stock_code,
                order_type="buy",
                quantity=order_quantity,
                price=order_price,
                is_mock=is_mock,
                **hook_kw,
            )
        else:
            result = await _call_kis(
                kis.order_korea_stock,
                stock_code=stock_code,
                order_type="sell",
                quantity=order_quantity,
                price=order_price,
                is_mock=is_mock,
                **hook_kw,
            )
    finally:
        deactivate_live_shadow_witness(witness_token)

    if original_price is not None and order_price != original_price:
        result["original_price"] = original_price
        result["adjusted_price"] = order_price
        result["tick_adjusted"] = True
    return result


async def _execute_us_order(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    is_mock: bool = False,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    send_outcome: OrderSendOutcomeTracker | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    edge_url = get_kis_mock_edge_url() if is_mock else None
    if edge_url is not None:
        # The edge US port has no exchange-code or market-order representation.
        # Do not instantiate KIS or query its exchange resolver on this path:
        # unsupported inputs fail closed before any edge command is sent.
        command = build_kis_mock_us_execution_command(
            command_id=idempotency_key,
            side=side,
            stock_code=symbol,
            quantity=int(quantity) if quantity else 0,
            price=price if price is not None else 0,
            order_type=order_type,
        )
        try:
            return await execute_kis_mock_command(
                base_url=edge_url,
                command=command,
                pre_send_hook=pre_send_hook,
                send_outcome=send_outcome,
            )
        except BrokerEdgeOutcomeUnknown as edge_exc:
            raise OrderSendOutcomeUnknown(
                edge_exc,
                error_code="unknown_pending_reconcile",
                edge_error_code=edge_exc.error_code,
            ) from edge_exc
        except httpx.RequestError as edge_exc:
            raise OrderSendOutcomeUnknown(
                edge_exc,
                error_code="unknown_pending_reconcile",
                edge_error_code="edge_transport_error",
            ) from edge_exc

    kis = _create_kis_client(is_mock=is_mock)
    exchange_code = await get_us_exchange_by_symbol(symbol)

    # Pass the live observation wrapper or the original mock hook when present.
    hook_kw = {"pre_send_hook": pre_send_hook} if pre_send_hook is not None else {}
    if side == "buy":
        return await _call_kis(
            kis.buy_overseas_stock,
            symbol=symbol,
            exchange_code=exchange_code,
            quantity=int(quantity) if quantity else 0,
            price=price if price else 0.0,
            is_mock=is_mock,
            **hook_kw,
        )
    return await _call_kis(
        kis.sell_overseas_stock,
        symbol=symbol,
        exchange_code=exchange_code,
        quantity=int(quantity) if quantity else 0,
        price=price if price else 0.0,
        is_mock=is_mock,
        **hook_kw,
    )


# ---------------------------------------------------------------------------
# _place_order_impl sub-steps
# ---------------------------------------------------------------------------


def _validate_inputs(
    symbol: str,
    side: str,
    order_type: str,
    price: float | None,
    amount: float | None,
    quantity: float | None,
) -> tuple[str, str, str]:
    """Validate and normalize basic inputs. Returns (symbol, side, order_type)."""
    symbol = (symbol or "").strip()
    if not symbol:
        raise CallerInputError("symbol is required")

    side_lower = side.lower().strip()
    if side_lower not in ("buy", "sell"):
        raise CallerInputError("side must be 'buy' or 'sell'")

    order_type_lower = order_type.lower().strip()
    if order_type_lower not in ("limit", "market"):
        raise CallerInputError("order_type must be 'limit' or 'market'")

    if order_type_lower == "limit" and price is None:
        raise CallerInputError("price is required for limit orders")

    if amount is not None and quantity is not None:
        raise CallerInputError(
            "amount and quantity cannot both be specified. "
            "Use amount for notional-based buying or quantity for unit-based buying."
        )

    if amount is not None and side_lower != "buy":
        raise CallerInputError(
            "amount can only be used for buy orders. Use quantity for sell orders."
        )

    return symbol, side_lower, order_type_lower


async def _fetch_current_price(
    normalized_symbol: str,
    market_type: str,
    order_type: str,
    price: float | None,
    *,
    require_fresh_quote: bool = False,
) -> float:
    """Fetch current price, falling back to limit price when available.

    A marketable parking buy needs a real quote to enforce its premium band, so
    that narrow path must fail closed rather than manufacture one from its limit.
    """
    try:
        current_price = await _get_current_price_for_order(
            normalized_symbol, market_type
        )
    except Exception:
        if require_fresh_quote:
            raise ValueError("quote_unavailable") from None
        if order_type == "limit" and price is not None:
            current_price = float(price)
        else:
            raise

    if current_price is None:
        if require_fresh_quote:
            raise ValueError("quote_unavailable")
        if order_type == "limit" and price is not None:
            current_price = float(price)
        else:
            raise ValueError(f"Failed to get current price for {normalized_symbol}")

    return current_price


async def _build_preview(
    *,
    normalized_symbol: str,
    side: str,
    order_type: str,
    order_quantity: float | None,
    price: float | None,
    current_price: float,
    market_type: str,
    defensive_trim_ctx: DefensiveTrimContext | None,
    is_mock: bool = False,
    scalping_exit_ctx: ScalpingExitContext | None = None,
    loss_cut_ctx: ov.LossCutContext | None = None,
    cash_funding_ctx: ov.CashFundingContext | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
    allow_marketable_parking_buy: bool = False,
) -> dict[str, Any]:
    """Run preview and enrich result with defaults."""
    dry_run_result = await _preview_order(
        symbol=normalized_symbol,
        side=side,
        order_type=order_type,
        quantity=order_quantity,
        price=price,
        current_price=current_price,
        market_type=market_type,
        defensive_trim_ctx=defensive_trim_ctx,
        is_mock=is_mock,
        scalping_exit_ctx=scalping_exit_ctx,
        loss_cut_ctx=loss_cut_ctx,
        cash_funding_ctx=cash_funding_ctx,
        parking_sell_ctx=parking_sell_ctx,
        allow_marketable_parking_buy=allow_marketable_parking_buy,
    )
    if not isinstance(dry_run_result, dict):
        raise ValueError("Order preview returned invalid result")
    if dry_run_result.get("error"):
        raise CallerInputError(str(dry_run_result["error"]))

    if (
        side == "sell"
        and order_quantity is not None
        and dry_run_result.get("quantity") is None
    ):
        dry_run_result["quantity"] = order_quantity

    dry_run_result.setdefault("symbol", normalized_symbol)
    dry_run_result.setdefault("side", side)
    dry_run_result.setdefault("order_type", order_type)
    if dry_run_result.get("price") is None:
        dry_run_result["price"] = current_price if order_type == "market" else price
    return dry_run_result


async def _handle_buy_journal(
    *,
    normalized_symbol: str,
    market_type: str,
    dry_run_result: dict[str, Any],
    thesis: str | None,
    strategy: str | None,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    indicators_snapshot: dict[str, Any] | None,
) -> tuple[bool, int | None, str | None, str | None]:
    """Create trade journal for buy orders.

    Returns:
        (journal_created, journal_id, journal_status, journal_warning)
    """
    try:
        journal_result = await _create_trade_journal_for_buy(
            symbol=normalized_symbol,
            market_type=market_type,
            preview=dry_run_result,
            thesis=typing_cast(str, thesis),
            strategy=typing_cast(str, strategy),
            target_price=target_price,
            stop_loss=stop_loss,
            min_hold_days=min_hold_days,
            notes=notes,
            indicators_snapshot=indicators_snapshot,
        )
        return (
            journal_result["journal_created"],
            journal_result["journal_id"],
            journal_result["journal_status"],
            None,
        )
    except Exception as journal_exc:
        warning = f"trade journal creation failed after order execution: {journal_exc}"
        logger.warning(warning)
        return False, None, None, warning


async def _handle_sell_journal(
    *,
    normalized_symbol: str,
    dry_run_result: dict[str, Any],
    order_quantity: float | None,
    current_price: float,
    exit_reason: str | None,
    reason: str,
    journal_warning: str | None,
    defensive_trim_ctx: DefensiveTrimContext | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Close journals for sell orders.

    Returns:
        (journal_close_result, updated_journal_warning)
    """
    try:
        preview_qty = _to_float(dry_run_result.get("quantity"), default=0.0)
        preview_price = _to_float(dry_run_result.get("price"), default=0.0)
        resolved_sell_qty = (
            preview_qty if preview_qty > 0 else _to_float(order_quantity, default=0.0)
        )
        resolved_sell_price = (
            preview_price
            if preview_price > 0
            else _to_float(current_price, default=0.0)
        )
        journal_close_result = await _close_journals_on_sell(
            symbol=normalized_symbol,
            sell_quantity=resolved_sell_qty,
            sell_price=resolved_sell_price,
            exit_reason=exit_reason or reason,
            defensive_trim_ctx=defensive_trim_ctx,
        )
        return journal_close_result, journal_warning
    except Exception as journal_exc:
        updated_warning = _append_journal_warning(
            journal_warning, f"journal close failed after sell: {journal_exc}"
        )
        logger.warning("Failed to close journals on sell: %s", journal_exc)
        return None, updated_warning


async def _save_and_link_fill(
    *,
    normalized_symbol: str,
    market_type: str,
    side: str,
    execution_result: dict[str, Any],
    dry_run_result: dict[str, Any],
    journal_created: bool,
) -> tuple[bool, str | None, str | None]:
    """Save order fill to DB and link to journal.

    Returns:
        (fill_recorded, journal_status, journal_warning)
    """
    order_id = execution_result.get("uuid") or execution_result.get("odno")
    price_val = _to_float(dry_run_result.get("price"), default=0.0)
    qty_val = _to_float(dry_run_result.get("quantity"), default=0.0)
    amt_val = _to_float(dry_run_result.get("estimated_value"), default=0.0)
    fee_val = _to_float(dry_run_result.get("fee"), default=0.0)
    currency = "KRW" if market_type != "equity_us" else "USD"
    account_name = "upbit" if market_type == "crypto" else "kis"

    try:
        trade_id = await _save_order_fill(
            symbol=normalized_symbol,
            instrument_type=market_type,
            side=side,
            price=price_val,
            quantity=qty_val,
            total_amount=amt_val,
            fee=fee_val,
            currency=currency,
            account=account_name,
            order_id=str(order_id) if order_id else None,
        )

        if trade_id:
            await _link_journal_to_fill(normalized_symbol, trade_id)
            if journal_created:
                return True, "active", None
            return True, None, None
        elif journal_created:
            return (
                False,
                None,
                "trade journal created but fill was not recorded; journal remains draft",
            )
        return False, None, None
    except Exception as db_exc:
        logger.warning("Failed to record fill to DB: %s", db_exc)
        return False, None, None


async def _record_fill_and_journals(
    *,
    side: str,
    normalized_symbol: str,
    market_type: str,
    execution_result: dict[str, Any],
    dry_run_result: dict[str, Any],
    order_quantity: float | None,
    current_price: float,
    avg_price: float,
    reason: str,
    exit_reason: str | None,
    thesis: str | None,
    strategy: str | None,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    indicators_snapshot: dict[str, Any] | None,
    defensive_trim_ctx: DefensiveTrimContext | None,
) -> dict[str, Any]:
    """Save fill to DB, manage journals (create for buy, close for sell)."""
    journal_created = False
    journal_id: int | None = None
    journal_status: str | None = None
    journal_warning: str | None = None

    if side == "buy":
        (
            journal_created,
            journal_id,
            journal_status,
            journal_warning,
        ) = await _handle_buy_journal(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
            dry_run_result=dry_run_result,
            thesis=thesis,
            strategy=strategy,
            target_price=target_price,
            stop_loss=stop_loss,
            min_hold_days=min_hold_days,
            notes=notes,
            indicators_snapshot=indicators_snapshot,
        )

    # Record stop-loss cooldown for crypto sells below threshold
    if (
        market_type == "crypto"
        and side == "sell"
        and avg_price > 0
        and current_price <= avg_price * (1 - CRYPTO_STOP_LOSS_PCT)
    ):
        try:
            cooldown_service = _get_crypto_trade_cooldown_service()
            await cooldown_service.record_stop_loss(normalized_symbol)
        except Exception as cooldown_exc:
            logger.warning("Failed to record stop-loss cooldown: %s", cooldown_exc)

    # Save fill to DB
    fill_recorded, fill_journal_status, fill_warning = await _save_and_link_fill(
        normalized_symbol=normalized_symbol,
        market_type=market_type,
        side=side,
        execution_result=execution_result,
        dry_run_result=dry_run_result,
        journal_created=journal_created,
    )
    if fill_journal_status:
        journal_status = fill_journal_status
    if fill_warning:
        journal_warning = _append_journal_warning(journal_warning, fill_warning)

    # Close journals for sell orders
    journal_close_result: dict[str, Any] | None = None
    if side == "sell":
        journal_close_result, journal_warning = await _handle_sell_journal(
            normalized_symbol=normalized_symbol,
            dry_run_result=dry_run_result,
            order_quantity=order_quantity,
            current_price=current_price,
            exit_reason=exit_reason,
            reason=reason,
            journal_warning=journal_warning,
            defensive_trim_ctx=defensive_trim_ctx,
        )

    result: dict[str, Any] = {
        "fill_recorded": fill_recorded,
        "journal_created": journal_created,
        "journal_id": journal_id,
        "journal_status": journal_status,
    }
    if journal_close_result:
        result["journals_closed"] = journal_close_result["journals_closed"]
        result["journals_kept"] = journal_close_result["journals_kept"]
        result["closed_journal_ids"] = journal_close_result["closed_ids"]
    if journal_warning:
        result["journal_warning"] = journal_warning
    return result


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _build_dry_run_response(
    dry_run_result: dict[str, Any],
    balance_warning: str | None,
) -> dict[str, Any]:
    """Build the dry-run preview response."""
    result = {
        "success": True,
        "dry_run": True,
        **dry_run_result,
        "message": "Order preview (dry_run=True)",
    }
    if balance_warning:
        result["warning"] = balance_warning
    return result


def _build_dry_run_blocked_response(
    dry_run_result: dict[str, Any],
    balance_error: dict[str, Any],
) -> dict[str, Any]:
    """ROB-625 — dry_run 잔액부족 차단 응답.

    live와 동일하게 success=False로 차단하되, 프리뷰 본문(estimated_value/fee 등)을
    유지해 운영자가 입금액을 산정할 수 있게 한다. ``balance_error`` 가 success/error/
    insufficient_balance(_detail) 차단 플래그를 덮어쓰도록 뒤에 병합한다.
    """
    return {
        **dry_run_result,
        **balance_error,
        "dry_run": True,
    }


async def _mock_order_intent_id(key: str) -> int | None:
    async with _order_session_factory()() as db:
        return await OrderSendIntentService(db).reservation_id(
            account_scope="kis_mock", idempotency_key=key
        )


def _duplicate_order_intent_message(account_scope: str, *, is_mirror: bool) -> str:
    if account_scope == "kis_mock" and is_mirror:
        return (
            "이 미러 아이템은 이미 KIS mock 미러 전송 intent가 있어 "
            "중복 전송을 차단했습니다 "
            "(duplicate mock mirror intent; duplicate order intent). "
            "kis_mock_order_ledger의 report_item_uuid/mirror_cohort 상태를 "
            "확인하세요."
        )
    return (
        "동일 주문이 오늘 이미 전송되어 중복 전송을 차단했습니다 "
        "(duplicate order intent). 재전송하지 말고 reconcile로 접수 여부를 "
        "확인하세요. 익일 재배치는 허용됩니다."
    )


async def _execute_and_record(
    *,
    normalized_symbol: str,
    side: str,
    order_type: str,
    order_quantity: float | None,
    price: float | None,
    market_type: str,
    current_price: float,
    avg_price: float,
    dry_run_result: dict[str, Any],
    order_amount: float,
    reason: str,
    exit_reason: str | None,
    exit_intent: str | None = None,
    thesis: str | None,
    strategy: str | None,
    target_price: float | None,
    stop_loss: float | None,
    min_hold_days: int | None,
    notes: str | None,
    indicators_snapshot: dict[str, Any] | None,
    defensive_trim_ctx: DefensiveTrimContext | None,
    order_error_fn: Any,
    is_mock: bool = False,
    correlation_id: str | None = None,
    report_item_uuid: uuid.UUID | None = None,
    approval_hash_digest: str | None = None,
    received_at: float | None = None,
    idempotency_key: str | None = None,
    reserve_mock_idempotency: bool = True,
    mock_key_was_supplied: bool = True,
    mock_rung: str | int | None = None,
    mirror_cohort: str | None = None,
    mirror_source_bucket: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    on_broker_completed: Callable[[Any], Awaitable[None]] | None = None,
    send_outcome: OrderSendOutcomeTracker | None = None,
    prevalidated_wire: PrevalidatedCryptoWire | None = None,
) -> dict[str, Any]:
    """Execute a live order, record history, fills, and journals."""
    from app.services.brokers.kis.domestic_attempt import current_attempt
    from app.services.brokers.kis.live_tasks import settle_within

    live_attempt = current_attempt()
    e1_live_submit = live_attempt is not None and live_attempt.expects_order_ack
    post_ack_warnings: list[str] = []
    total_started_at = time.perf_counter()
    submit_path = "edge" if is_mock and get_kis_mock_edge_url() else "direct"
    account_scope = (
        "kis_mock_us"
        if is_mock and market_type == "equity_us"
        else "kis_mock"
        if is_mock
        else "kis_live"
        if market_type in {"equity_kr", "equity_us"}
        else "upbit_live"
    )
    metric_market = {
        "equity_kr": "kr",
        "equity_us": "us",
        "crypto": "crypto",
    }.get(market_type)
    metric_venue = "upbit" if market_type == "crypto" else "kis"
    metric_account_kind = account_kind_for_mode(
        account_scope, shadow=mirror_cohort == "mock_counterfactual"
    )
    if metric_market is not None:
        record_execution_stage(
            venue=metric_venue,
            market=metric_market,
            account_kind=metric_account_kind,
            stage="receive",
            outcome="success",
            duration_seconds=max(
                0.0,
                time.perf_counter()
                - (received_at if received_at is not None else total_started_at),
            ),
        )
    broker_ms: float | None = None
    protection_lease_cleanup_warning: str | None = None
    # Pre-submit attribution gate (kis_mock). Deliberately the FIRST thing in
    # this function: an unattributed mock order must not reach the broker at
    # all, not even the baseline holdings read below. Resolution is pure, and
    # the signal row is committed before the send — so an order that exists at
    # the broker always has a durable owner, even if this process dies between
    # the POST and the ledger write.
    kis_mock_attribution: KisMockAttribution | None = None
    if is_mock:
        detect_started_at = time.perf_counter()
        try:
            kis_mock_attribution = resolve_attribution(
                symbol=normalized_symbol,
                side=side,
                # Mint from the same normalized preview values the post-send
                # path used, so the id is unchanged — only earlier.
                price=_to_float(dry_run_result.get("price"), default=0.0),
                quantity=_to_float(dry_run_result.get("quantity"), default=0.0),
                strategy=strategy,
                correlation_id=correlation_id,
                mirror_cohort=mirror_cohort,
            )
        except MissingAttribution as attribution_exc:
            if metric_market is not None:
                record_execution_stage(
                    venue=metric_venue,
                    market=metric_market,
                    account_kind=metric_account_kind,
                    stage="detect",
                    outcome="blocked",
                    duration_seconds=time.perf_counter() - detect_started_at,
                )
            logger.warning(
                "kis_mock order blocked, unattributed: symbol=%s side=%s missing=%s",
                normalized_symbol,
                side,
                list(attribution_exc.missing),
            )
            err = order_error_fn(str(attribution_exc))
            err["error_code"] = getattr(
                attribution_exc, "error_code", "attribution_required"
            )
            err["missing_attribution"] = list(attribution_exc.missing)
            return err
        if metric_market is not None:
            record_execution_stage(
                venue=metric_venue,
                market=metric_market,
                account_kind=metric_account_kind,
                stage="detect",
                outcome="success",
                duration_seconds=time.perf_counter() - detect_started_at,
            )

        try:
            async with _order_session_factory()() as signal_db:
                await record_signal(
                    signal_db,
                    attribution=kis_mock_attribution,
                    symbol=normalized_symbol,
                    decision="order",
                    instrument_type=market_type,
                    side=side,
                    intended_quantity=order_quantity,
                    intended_price=price,
                    report_item_uuid=report_item_uuid,
                    detail={
                        "reason": reason or None,
                        "order_type": order_type,
                        "mirror_cohort": mirror_cohort,
                        "mirror_source_bucket": mirror_source_bucket,
                    },
                )
        except Exception as signal_exc:  # noqa: BLE001 — no record, no send
            # Fail closed. A send we cannot attribute durably is exactly the
            # untraceable order this gate exists to prevent.
            logger.error(
                "kis_mock signal record failed, refusing to send: "
                "symbol=%s side=%s correlation_id=%s error=%s",
                normalized_symbol,
                side,
                kis_mock_attribution.correlation_id,
                describe_exception(signal_exc),
            )
            err = order_error_fn(
                "kis_mock signal ledger write failed; order not sent "
                f"({describe_exception(signal_exc)})"
            )
            err["error_code"] = "signal_record_unavailable"
            return err

        # From here on the ledger row inherits the pre-submit attribution
        # rather than re-deriving it after the fact.
        correlation_id = kis_mock_attribution.correlation_id
        strategy = kis_mock_attribution.strategy

    # ROB-102: capture pre-order KIS mock holdings as the reconciler baseline.
    # Best-effort — failure leaves the column NULL and the reconciler will
    # surface the row as `baseline_missing → anomaly` for operator review.
    kis_mock_baseline_qty: Decimal | None = None
    if is_mock:
        from app.mcp_server.tooling.kis_mock_ledger import (
            _fetch_kis_mock_baseline_qty,
        )

        kis_mock_baseline_qty = await _fetch_kis_mock_baseline_qty(
            normalized_symbol=normalized_symbol, market_type=market_type
        )

    # G1 (#728): this is deliberately after the kis_mock attribution gate and
    # immediately before ROB-653 intent reservation.  A rejected protected
    # sell must neither reach a broker nor consume an idempotency reservation.
    # The lease does the all-live DB lookup required by Q15; only an active
    # protected key obtains a dedicated advisory-lock session and triggers the
    # extra fresh broker holding read.
    protection_lease: Any | None = None
    if side == "sell" and not is_mock:
        try:
            protection_lease = await prepare_live_sell_lease(
                account_scope=account_scope,
                market=_normalize_market_type_to_external(market_type),
                symbol=normalized_symbol,
            )
        except ProtectionStateUnavailable:
            err = order_error_fn(
                "Protected position state is unavailable; sell not sent."
            )
            err["error_code"] = "protection_state_unavailable"
            return err

        if protection_lease.active:
            try:
                fresh_holdings = await _get_holdings_for_order(
                    normalized_symbol,
                    market_type,
                    is_mock=False,
                )
            except Exception:  # noqa: BLE001 - malformed/missing fresh evidence blocks
                fresh_holdings = None
            try:
                decision = await protection_lease.evaluate(
                    quantity=order_quantity,
                    kind="new",
                    fresh_broker_sellable=(
                        None
                        if fresh_holdings is None
                        else fresh_holdings.get("broker_sellable_quantity")
                    ),
                    fresh_broker_held=(
                        None
                        if fresh_holdings is None
                        else fresh_holdings.get("total_quantity")
                    ),
                    sellable_observed=(
                        fresh_holdings is not None
                        and fresh_holdings.get("sellable_observed") is True
                    ),
                )
            except BaseException:
                await protection_lease.release()
                raise
            if not decision.allowed:
                await protection_lease.release()
                err = order_error_fn("Protected quantity floor blocks this sell order.")
                if decision.block is not None:
                    err.update(decision.block.payload())
                return err

    # ROB-653 P6-B — KIS has no broker idempotency key; reserve a local intent
    # row before the send. A same-key send the same trading day fails closed.
    # Crypto/Upbit is excluded (it uses the broker-side content identifier).
    intent_account_scope: str | None = None
    intent_key: str | None = None
    intent_reserved = False
    # Internal callers may opt out of reserving the preview's derived key;
    # public mock tools reserve it just as the live tools do.
    if (
        not is_mock
        and idempotency_key is not None
        and market_type
        in (
            "equity_kr",
            "equity_us",
        )
    ):
        intent_account_scope = "kis_live"
        intent_key = idempotency_key
    elif (
        is_mock
        and mirror_cohort == "mock_counterfactual"
        and correlation_id is not None
        and market_type in ("equity_kr", "equity_us")
    ):
        intent_account_scope = "kis_mock"
        intent_key = correlation_id
    elif (
        is_mock
        and reserve_mock_idempotency
        and idempotency_key is not None
        and market_type in ("equity_kr", "equity_us")
    ):
        intent_account_scope = "kis_mock"
        intent_key = idempotency_key

    intent_row_id: int | None = None
    secondary_intent_key: str | None = None
    secondary_intent_row_id: int | None = None
    try:
        if intent_account_scope is not None and intent_key is not None:
            async with _order_session_factory()() as intent_db:
                try:
                    # ROB-1263 r2 / B-5: keep the row id. Releasing by
                    # (scope, key) alone deletes *whatever* row currently carries
                    # that key, so a stale failure path can remove a replacement
                    # reservation made by a later attempt or a reconciler.
                    intents = OrderSendIntentService(intent_db)
                    if (
                        intent_account_scope == "kis_mock"
                        and send_outcome is not None
                        and send_outcome.board_request_ref is not None
                    ):
                        intent_row_id = await intents.reserve_board_mock(
                            idempotency_key=intent_key,
                            symbol=normalized_symbol,
                            side=side,
                        )
                    else:
                        intent_row_id = await intents.reserve(
                            account_scope=intent_account_scope,
                            idempotency_key=intent_key,
                            symbol=normalized_symbol,
                            side=side,
                        )
                    intent_reserved = True
                    if send_outcome is not None and intent_account_scope == "kis_mock":
                        send_outcome.reserved_intent_key = intent_key
                        send_outcome.reserved_intent_id = intent_row_id
                except DuplicateOrderIntent as duplicate:
                    if send_outcome is not None and intent_account_scope == "kis_mock":
                        send_outcome.duplicate_intent_key = intent_key
                        send_outcome.duplicate_intent_id = duplicate.reservation_id
                    logger.warning(
                        "KIS duplicate order intent blocked: scope=%s symbol=%s side=%s key=%s",
                        intent_account_scope,
                        normalized_symbol,
                        side,
                        intent_key,
                    )
                    if protection_lease is not None:
                        await protection_lease.release()
                    return order_error_fn(
                        _duplicate_order_intent_message(
                            intent_account_scope,
                            is_mirror=mirror_cohort == "mock_counterfactual",
                        )
                    )
    except BaseException:
        if protection_lease is not None:
            await protection_lease.release()
        raise

    async def _release_reserved_intent_after_send_failure(
        exc: BaseException,
        *,
        proven_not_sent: bool = False,
    ) -> bool:
        # ROB-1263 B-5: proven absence is the *only* pre-terminal release.
        #
        # The previous rule released a kis_mock mirror reservation on any
        # transport error and advertised a retry, on the theory that mock money
        # carries no risk.  That is the wrong axis: the risk is a duplicate
        # order at the broker and a lineage that can no longer say which send
        # produced it.  An error raised after the send boundary is
        # `unknown_pending_reconcile` — the claim is retained, the physical
        # account stays blocked from a same/conflicting submit, and no retry is
        # offered.  A missing outcome tracker proves even less than an ambiguous
        # one, so it also holds.
        if not intent_reserved or intent_key is None or not proven_not_sent:
            return False

        # ROB-1263 r3 — LIVE SCOPE RESTORED.
        #
        # r2 replaced this delete with `release_if_matches` for *every* scope,
        # including `kis_live`. That was an unapproved change to live order
        # behaviour: the J3B boundary is the mock branch, and "equivalent in
        # effect" was never mine to decide. The exact-row release is therefore
        # predicated on the mock scope, and `kis_live` takes the identical
        # `release(account_scope, idempotency_key)` it took before ROB-1263.
        release_is_mock_scope = intent_account_scope == "kis_mock"
        if release_is_mock_scope and intent_row_id is None:
            return False

        try:
            async with _order_session_factory()() as release_db:
                service = OrderSendIntentService(release_db)
                if release_is_mock_scope:
                    # Mock only: exact-row match (scope + row id + key + side), so
                    # a stale failure path cannot delete a replacement row.
                    deleted = await service.release_if_matches(
                        account_scope=intent_account_scope,
                        row_id=intent_row_id,
                        idempotency_key=intent_key,
                        side=side,
                    )
                    if (
                        secondary_intent_key is not None
                        and secondary_intent_row_id is not None
                    ):
                        deleted += await service.release_if_matches(
                            account_scope=intent_account_scope,
                            row_id=secondary_intent_row_id,
                            idempotency_key=secondary_intent_key,
                            side=side,
                        )
                else:
                    deleted = await service.release(
                        account_scope=intent_account_scope,
                        idempotency_key=intent_key,
                    )
        except Exception as release_exc:  # noqa: BLE001
            logger.warning(
                "KIS mock mirror intent release failed after send failure: "
                "symbol=%s side=%s key=%s send_error=%s release_error=%s",
                normalized_symbol,
                side,
                intent_key,
                describe_exception(exc),
                describe_exception(release_exc),
            )
            return False

        if deleted:
            if send_outcome is not None and release_is_mock_scope:
                send_outcome.reserved_intent_key = None
                send_outcome.reserved_intent_id = None
            logger.info(
                "KIS mock mirror intent released after send failure: "
                "symbol=%s side=%s key=%s send_error=%s",
                normalized_symbol,
                side,
                intent_key,
                describe_exception(exc),
            )
            return True
        return False

    # Mirrors retain their original correlation reservation as well as the
    # caller's idempotency reservation. Neither key may reach the broker twice.
    if (
        is_mock
        and intent_reserved
        and mirror_cohort == "mock_counterfactual"
        and reserve_mock_idempotency
        and idempotency_key is not None
        and idempotency_key != intent_key
    ):
        try:
            async with _order_session_factory()() as intent_db:
                secondary_intent_row_id = await OrderSendIntentService(
                    intent_db
                ).reserve(
                    account_scope="kis_mock",
                    idempotency_key=idempotency_key,
                    symbol=normalized_symbol,
                    side=side,
                )
                secondary_intent_key = idempotency_key
        except DuplicateOrderIntent as duplicate:
            await _release_reserved_intent_after_send_failure(
                duplicate, proven_not_sent=True
            )
            return order_error_fn(
                _duplicate_order_intent_message("kis_mock", is_mirror=True)
            )
        except BaseException as exc:
            await _release_reserved_intent_after_send_failure(exc, proven_not_sent=True)
            raise

    async def _send_to_broker() -> Any:
        # The optional pre_send_hook is threaded to the broker transport and
        # fired immediately before each real mutation HTTP attempt (including
        # eligible token/rate-limit re-sends). Callers without a hook retain
        # the existing execution behavior.
        nonlocal broker_ms, protection_lease_cleanup_warning
        edge_idempotency_key = idempotency_key
        if (
            is_mock
            and market_type == "equity_kr"
            and submit_path == "edge"
            and not mock_key_was_supplied
        ):
            edge_content = order_approval.build_order_canonical_payload(
                market_type=market_type,
                symbol=normalized_symbol,
                side=side,
                order_type=order_type,
                quantity=None if order_quantity is None else str(order_quantity),
                price=None if price is None else str(price),
            )
            edge_components: dict[str, Any] = {
                "correlation_id": correlation_id,
                "order": edge_content,
            }
            if mock_rung is not None:
                edge_components["rung"] = str(mock_rung)
            edge_identity = json.dumps(
                edge_components,
                sort_keys=True,
                separators=(",", ":"),
            )
            edge_idempotency_key = (
                "km-"
                + uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"kis_mock_edge:{edge_identity}",
                ).hex
            )
        broker_started_at = time.perf_counter()
        try:
            broker_stage = (
                execution_stage(
                    venue=metric_venue,
                    market=metric_market,
                    account_kind=metric_account_kind,
                    stage="broker_accept",
                )
                if metric_market is not None
                else nullcontext(None)
            )
            with broker_stage as broker_observation:
                broker_result = None
                try:
                    broker_result = await _execute_order(
                        symbol=normalized_symbol,
                        side=side,
                        order_type=order_type,
                        quantity=order_quantity,
                        price=price,
                        market_type=market_type,
                        is_mock=is_mock,
                        identifier=idempotency_key if market_type == "crypto" else None,
                        pre_send_hook=pre_send_hook,
                        send_outcome=send_outcome,
                        idempotency_key=edge_idempotency_key,
                        **(
                            {"prevalidated_wire": prevalidated_wire}
                            if prevalidated_wire is not None
                            else {}
                        ),
                    )
                except PreSendFreshnessError:
                    if broker_observation is not None:
                        broker_observation.mark("blocked")
                    raise
                except OrderSendOutcomeUnknown:
                    if broker_observation is not None:
                        broker_observation.mark("uncertain")
                    raise
                except httpx.RequestError:
                    if broker_observation is not None and (
                        send_outcome is None
                        or send_outcome.disposition
                        is not OrderSendDisposition.NOT_CREATED
                    ):
                        broker_observation.mark("uncertain")
                    raise
                except BaseException:
                    if broker_observation is not None:
                        broker_observation.mark("failure")
                    raise
                finally:
                    if on_broker_completed is not None:
                        await on_broker_completed(broker_result)
        except BaseException:
            if protection_lease is not None:
                cleanup = release_live_sell_lease_preserving_outcome(
                    protection_lease,
                    operation="g1_order_send",
                    broker_response_observed=False,
                )
                if e1_live_submit:
                    try:
                        await settle_within(
                            cleanup,
                            seconds=_E1_CLEANUP_TIMEOUT_SECONDS,
                            grace=_E1_LEASE_CLEANUP_GRACE_SECONDS,
                        )
                    except Exception as exc:  # noqa: BLE001 - preserve original failure
                        logger.error(
                            "kis live lease cleanup failed: error_class=%s",
                            type(exc).__name__,
                        )
                else:
                    await cleanup
            raise
        else:
            cleanup = release_live_sell_lease_preserving_outcome(
                protection_lease,
                operation="g1_order_send",
            )
            if (
                e1_live_submit
                and live_attempt is not None
                and live_attempt.acknowledgment
            ):
                try:
                    protection_lease_cleanup_warning = await settle_within(
                        cleanup,
                        seconds=_E1_CLEANUP_TIMEOUT_SECONDS,
                        grace=_E1_LEASE_CLEANUP_GRACE_SECONDS,
                    )
                except Exception as exc:  # noqa: BLE001 - ACK remains authoritative
                    protection_lease_cleanup_warning = (
                        f"live_sell_lease_cleanup_unproven:{type(exc).__name__}"
                    )
                    logger.error(
                        "kis live lease cleanup failed: error_class=%s",
                        type(exc).__name__,
                    )
                if protection_lease_cleanup_warning is not None:
                    post_ack_warnings.append(protection_lease_cleanup_warning)
            else:
                protection_lease_cleanup_warning = await cleanup
            return broker_result
        finally:
            broker_ms = (time.perf_counter() - broker_started_at) * 1000

    try:
        if metric_market is not None:
            record_execution_stage(
                venue=metric_venue,
                market=metric_market,
                account_kind=metric_account_kind,
                stage="gate",
                outcome="success",
                duration_seconds=max(
                    0.0,
                    time.perf_counter() - total_started_at - (broker_ms or 0) / 1000,
                ),
            )
        execution_result = await _send_to_broker()
        if send_outcome is not None and not (
            not is_mock
            and market_type == "equity_kr"
            and has_pilot_dispatch()
            and send_outcome.disposition is OrderSendDisposition.ACCEPTED
        ):
            # Other outcomes still require result normalization. The verified
            # P2 ACK retains its transport proof through the separate 5xx guard.
            send_outcome.mark_unknown()
    except PreSendFreshnessError as fresh_exc:
        if metric_market is not None and any(
            str(reason).lower() == "stale_quote" for reason in fresh_exc.reason_codes
        ):
            record_stale_quote_block(
                venue=metric_venue,
                market=metric_market,
                account_kind=metric_account_kind,
            )
        await _release_reserved_intent_after_send_failure(
            fresh_exc,
            proven_not_sent=True,
        )
        logger.info(
            "pre-send freshness block symbol=%s side=%s reasons=%s",
            normalized_symbol,
            side,
            list(fresh_exc.reason_codes),
        )
        return {
            "success": False,
            "pre_send_blocked": True,
            "reason_codes": list(fresh_exc.reason_codes),
            "detail": f"{type(fresh_exc).__name__}: {fresh_exc}"[:200],
            "account_mode": "kis_mock" if is_mock else market_type,
            "dry_run": False,
        }
    except httpx.RequestError as send_exc:
        # Preserve the transport boundary's explicit state: token/client setup
        # can raise before dispatch (NOT_CREATED), while an actual send marks
        # UNKNOWN immediately before crossing the HTTP boundary.
        # ROB-1263 r4 / operator §87 — LIVE CALL CONDITION RESTORED.
        #
        # r2/r3 passed `proven_not_sent` here, which let the `kis_live` scope
        # reach the release. origin/main passes nothing, so live returns from the
        # guard without touching the reservation, and that is what ships. The
        # "release on proven not-sent" idea is a live-side change owned by
        # ROB-1279 and is deliberately absent here.
        await _release_reserved_intent_after_send_failure(send_exc)
        if (
            send_outcome is not None
            and send_outcome.disposition is OrderSendDisposition.NOT_CREATED
        ):
            logger.error(
                "execute_order failed before dispatch: market_type=%s, "
                "symbol=%s, side=%s, error=%s",
                market_type,
                normalized_symbol,
                side,
                describe_exception(send_exc),
            )
            raise OrderSendNotCreated(send_exc) from send_exc
        # ROB-645: the order POST itself timed out / failed with no broker response.
        # Outcome is UNKNOWN (the order may have been accepted) — never re-send;
        # reconcile. ROB-1263 B-5 removed the kis_mock mirror exception: an
        # unproven send holds its claim and advertises no retry on any lane.
        logger.error(
            "execute_order 실패(outcome unknown): stage=execute_order, "
            "market_type=%s, symbol=%s, side=%s, error=%s",
            market_type,
            normalized_symbol,
            side,
            describe_exception(send_exc),
        )
        raise OrderSendOutcomeUnknown(send_exc) from send_exc
    except Exception as exec_exc:
        # Not proven unsent: an arbitrary failure after the send boundary is
        # uncertainty, so the reservation is deliberately retained.
        await _release_reserved_intent_after_send_failure(exec_exc)
        logger.error(
            "execute_order 실패: stage=execute_order, market_type=%s, "
            "symbol=%s, side=%s, error=%s",
            market_type,
            normalized_symbol,
            side,
            exec_exc,
        )
        raise

    if send_outcome is not None and send_outcome.has_untrusted_server_error_response:
        # KIS sometimes carries a success-shaped provider body with HTTP 5xx.
        # It is not accepted evidence: do not write an accepted ledger row or
        # let the round trip advance before explicit reconciliation.
        raise OrderSendOutcomeUnknown(
            RuntimeError(
                "KIS order response outcome unknown after HTTP "
                f"{send_outcome.last_http_status}"
            )
        )

    observed_attempt_id = getattr(pre_send_hook, "attempt_id", None)
    if observed_attempt_id is not None:
        try:
            from app.mcp_server.tooling.kis_live_ledger import _derive_live_send_status
            from app.services.decision_evidence import (
                observation_session,
                schedule_order_attempt_outcome,
            )

            if market_type == "crypto":
                accepted = bool(execution_result.get("uuid"))
            else:
                order_no = execution_result.get("odno") or execution_result.get(
                    "ord_no"
                )
                accepted = (
                    _derive_live_send_status(
                        rt_cd=str(execution_result.get("rt_cd", "")) or None,
                        order_no=str(order_no) if order_no else None,
                    )
                    == "accepted"
                )
            if accepted:
                schedule_order_attempt_outcome(
                    observation_session, observed_attempt_id, "sent"
                )

        except Exception:  # noqa: BLE001 - observation setup never gates orders
            logger.error("decision_order_evidence reason=outcome_setup_failed")

    history = _record_order_history(
        symbol=normalized_symbol,
        side=side,
        order_type=order_type,
        quantity=order_quantity,
        price=price,
        amount=order_amount,
        reason=reason,
        dry_run=False,
        defensive_trim=defensive_trim_ctx is not None,
        approval_issue_id=(
            defensive_trim_ctx.approval_issue_id if defensive_trim_ctx else None
        ),
        requester_agent_id=(
            defensive_trim_ctx.requester_agent_id if defensive_trim_ctx else None
        ),
        caller_source=get_caller_source() if defensive_trim_ctx else None,
    )
    if e1_live_submit and live_attempt is not None and live_attempt.acknowledgment:
        try:
            await settle_within(
                history,
                seconds=_E1_CLEANUP_TIMEOUT_SECONDS,
                grace=_E1_HISTORY_CLEANUP_GRACE_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - history cannot discard an ACK
            logger.error(
                "kis live order history failed: error_class=%s", type(exc).__name__
            )
            post_ack_warnings.append(f"order_history_unavailable:{type(exc).__name__}")
    else:
        await history

    if e1_live_submit and post_ack_warnings:
        execution_result = {**execution_result, "post_ack_warnings": post_ack_warnings}

    total_ms = (time.perf_counter() - total_started_at) * 1000
    try:
        record_order_performance(
            path=submit_path,
            scope=account_scope,
            broker_ms=broker_ms,
            total_ms=total_ms,
            shadow=mirror_cohort == "mock_counterfactual",
        )
    except Exception:  # noqa: BLE001 - observability must not alter execution
        logger.debug("order performance telemetry unavailable", exc_info=True)
    performance_metadata: dict[str, Any] = {
        key: value
        for key, value in {
            "submit_path": submit_path,
            "broker_ms": round(broker_ms, 3) if broker_ms is not None else None,
            "total_ms": round(total_ms, 3),
        }.items()
        if value is not None
    }

    # KIS mock: write to dedicated ledger, skip live journal/fill paths entirely.
    if is_mock:
        from app.mcp_server.tooling.kis_mock_ledger import _record_kis_mock_order

        if send_outcome is not None and send_outcome.board_request_ref is not None:
            performance_metadata["board_request_ref"] = send_outcome.board_request_ref
        fill_stage = (
            execution_stage(
                venue=metric_venue,
                market=metric_market,
                account_kind=metric_account_kind,
                stage="fill_reconcile",
            )
            if metric_market is not None
            else nullcontext(None)
        )
        with fill_stage as fill_observation:
            result = await _record_kis_mock_order(
                normalized_symbol=normalized_symbol,
                market_type=market_type,
                side=side,
                order_type=order_type,
                dry_run_result=dry_run_result,
                execution_result=execution_result,
                reason=reason,
                thesis=thesis,
                strategy=strategy,
                notes=notes,
                holdings_baseline_qty=kis_mock_baseline_qty,
                correlation_id=correlation_id,
                target_price=target_price,
                min_hold_days=min_hold_days,
                report_item_uuid=report_item_uuid,
                mirror_cohort=mirror_cohort,
                mirror_source_bucket=mirror_source_bucket,
                extra_metadata=performance_metadata or None,
            )
            if fill_observation is not None and result.get("success") is not True:
                fill_observation.mark("uncertain")
        if send_outcome is not None:
            if result.get("success"):
                send_outcome.mark_accepted()
            elif result.get("reason") == "broker_rejected":
                send_outcome.mark_provider_rejected()
            else:
                send_outcome.mark_unknown()
        # Close the signal row out with what actually happened. Best-effort by
        # design: the attribution itself is already durable, so a failure here
        # degrades the outcome label, never the ownership of the order.
        if kis_mock_attribution is not None:
            try:
                async with _order_session_factory()() as outcome_db:
                    await mark_signal_outcome(
                        outcome_db,
                        correlation_id=kis_mock_attribution.correlation_id,
                        outcome_state=(
                            "submitted" if result.get("success") else "failed"
                        ),
                        suppressed_reason=(
                            None if result.get("success") else result.get("reason")
                        ),
                        detail_patch={
                            "order_no": result.get("order_no"),
                            "status": result.get("status"),
                            "ledger_id": result.get("ledger_id"),
                        },
                    )
            except Exception as outcome_exc:  # noqa: BLE001
                logger.warning(
                    "kis_mock signal outcome update failed correlation_id=%s: %s",
                    kis_mock_attribution.correlation_id,
                    describe_exception(outcome_exc),
                )
        return result

    # ROB-395: live KR orders record accepted-only to the live ledger; fills,
    # journals, and realized_pnl are applied later by kis_live_reconcile_orders
    # from order-id-keyed broker evidence. US/crypto live keep the legacy path.
    if not is_mock and market_type == "equity_kr":
        from app.mcp_server.tooling.kis_live_ledger import _record_kis_live_order

        result = await _record_kis_live_order(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
            side=side,
            order_type=order_type,
            dry_run_result=dry_run_result,
            execution_result=execution_result,
            reason=reason,
            exit_reason=exit_reason,
            exit_intent=exit_intent,
            thesis=thesis,
            strategy=strategy,
            target_price=target_price,
            stop_loss=stop_loss,
            min_hold_days=min_hold_days,
            notes=notes,
            indicators_snapshot=indicators_snapshot,
            report_item_uuid=report_item_uuid,
            approval_hash=approval_hash_digest,
            idempotency_key=idempotency_key,
        )
        return attach_live_sell_lease_cleanup_warning(
            result,
            protection_lease_cleanup_warning,
        )

    # ROB-407: US/해외 live 주문도 accepted-only 기록; fill/journal/pnl은
    # live_reconcile_orders가 broker 체결 증거(해외 일별주문)로만 반영.
    if not is_mock and market_type == "equity_us":
        from app.mcp_server.tooling.live_order_ledger import _record_live_order

        exchange = execution_result.get("ovrs_excg_cd") or (
            execution_result.get("output") or {}
        ).get("OVRS_EXCG_CD")
        result = await _record_live_order(
            broker="kis",
            account_scope="kis_live",
            market="us",
            normalized_symbol=normalized_symbol,
            exchange=str(exchange) if exchange else None,
            market_symbol=None,
            side=side,
            order_kind=order_type,
            currency="USD",
            order_no=execution_result.get("odno") or execution_result.get("ord_no"),
            order_time=execution_result.get("ord_tmd"),
            rt_cd=str(execution_result.get("rt_cd", "")) or None,
            response_message=execution_result.get("msg")
            or execution_result.get("msg1"),
            dry_run_result=dry_run_result,
            execution_result=execution_result,
            reason=reason,
            exit_reason=exit_reason,
            exit_intent=exit_intent,
            thesis=thesis,
            strategy=strategy,
            target_price=target_price,
            stop_loss=stop_loss,
            min_hold_days=min_hold_days,
            notes=notes,
            indicators_snapshot=indicators_snapshot,
            dt_approval_issue_id=(
                defensive_trim_ctx.approval_issue_id if defensive_trim_ctx else None
            ),
            dt_requester_agent_id=(
                defensive_trim_ctx.requester_agent_id if defensive_trim_ctx else None
            ),
            dt_caller_source=get_caller_source() if defensive_trim_ctx else None,
            report_item_uuid=report_item_uuid,
            approval_hash=approval_hash_digest,
            idempotency_key=idempotency_key,
        )
        return attach_live_sell_lease_cleanup_warning(
            result,
            protection_lease_cleanup_warning,
        )

    # ROB-407: crypto live 주문. 지정가 pending은 accepted-only(reconcile 위임),
    # 시장가는 전송 직후 inline evidence 확인으로 체결 반영.
    if not is_mock and market_type == "crypto":
        from app.mcp_server.tooling.live_order_ledger import _record_live_order

        # ROB-407: live crypto fills/journals are evidence-gated now, but the
        # stop-loss re-entry cooldown is a send-time intent guard that used to
        # live in _record_fill_and_journals. Preserve it here so a stop-loss
        # crypto sell still blocks immediate re-entry (decision: record at send).
        if (
            side == "sell"
            and avg_price > 0
            and current_price <= avg_price * (1 - CRYPTO_STOP_LOSS_PCT)
        ):
            try:
                cooldown_service = _get_crypto_trade_cooldown_service()
                await cooldown_service.record_stop_loss(normalized_symbol)
            except Exception as cooldown_exc:
                logger.warning("Failed to record stop-loss cooldown: %s", cooldown_exc)

        is_market = (order_type or "").lower() == "market" or price is None
        market_symbol = execution_result.get("market") or dry_run_result.get("market")
        result = await _record_live_order(
            broker="upbit",
            account_scope="upbit_live",
            market="crypto",
            normalized_symbol=normalized_symbol,
            exchange=None,
            market_symbol=str(market_symbol) if market_symbol else None,
            side=side,
            order_kind="market" if is_market else "limit",
            currency="KRW",
            order_no=execution_result.get("uuid"),
            order_time=execution_result.get("created_at"),
            rt_cd="0" if execution_result.get("uuid") else "1",
            response_message=execution_result.get("error") or None,
            dry_run_result=dry_run_result,
            execution_result=execution_result,
            reason=reason,
            exit_reason=exit_reason,
            exit_intent=exit_intent,
            thesis=thesis,
            strategy=strategy,
            target_price=target_price,
            stop_loss=stop_loss,
            min_hold_days=min_hold_days,
            notes=notes,
            indicators_snapshot=indicators_snapshot,
            inline_confirm=is_market,
            dt_approval_issue_id=(
                defensive_trim_ctx.approval_issue_id if defensive_trim_ctx else None
            ),
            dt_requester_agent_id=(
                defensive_trim_ctx.requester_agent_id if defensive_trim_ctx else None
            ),
            dt_caller_source=get_caller_source() if defensive_trim_ctx else None,
            report_item_uuid=report_item_uuid,
            approval_hash=approval_hash_digest,
            idempotency_key=idempotency_key,
        )
        return attach_live_sell_lease_cleanup_warning(
            result,
            protection_lease_cleanup_warning,
        )

    # Record phase: fills + journals
    record_result = await _record_fill_and_journals(
        side=side,
        normalized_symbol=normalized_symbol,
        market_type=market_type,
        execution_result=execution_result,
        dry_run_result=dry_run_result,
        order_quantity=order_quantity,
        current_price=current_price,
        avg_price=avg_price,
        reason=reason,
        exit_reason=exit_reason,
        thesis=thesis,
        strategy=strategy,
        target_price=target_price,
        stop_loss=stop_loss,
        min_hold_days=min_hold_days,
        notes=notes,
        indicators_snapshot=indicators_snapshot,
        defensive_trim_ctx=defensive_trim_ctx,
    )

    return attach_live_sell_lease_cleanup_warning(
        {
            "success": True,
            "dry_run": False,
            "preview": dry_run_result,
            "execution": execution_result,
            **record_result,
            "message": "Order placed and fill recorded successfully"
            if record_result["fill_recorded"]
            else "Order placed successfully",
        },
        protection_lease_cleanup_warning,
    )


def _build_order_error(
    message: str,
    source: str,
    symbol: str,
    market_type: str,
) -> dict[str, Any]:
    return {
        "success": False,
        "error": message,
        "source": source,
        "symbol": symbol,
        "instrument_type": market_type,
    }


def _upbit_no_create_code(exc: Exception, side: str) -> str | None:
    """Trust a narrowly allowlisted rejection from the original create POST."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    if (
        exc.response.status_code != 400
        or exc.request.method != "POST"
        or str(exc.request.url) != f"{upbit_service.UPBIT_REST}/orders"
    ):
        return None
    try:
        error = exc.response.json()["error"]["name"]
    except (KeyError, TypeError, ValueError):
        return None
    expected = "insufficient_funds_bid" if side == "buy" else "insufficient_funds_ask"
    return expected if error == expected else None


class OrderSendOutcomeUnknown(Exception):
    """ROB-645 — an order POST failed with no definitive broker response
    (timeout/network error), so we cannot tell whether the order was accepted.

    Raised ONLY around the actual send (``_execute_order``); a RequestError during
    a pre-send read (price/balance/preview) means the order was never submitted and
    must NOT be treated as outcome-unknown. Wraps the original transport exception.
    """

    def __init__(
        self,
        original: BaseException,
        *,
        retry_allowed: bool = False,
        retry_hint: str | None = None,
        error_code: str | None = None,
        edge_error_code: str | None = None,
    ) -> None:
        super().__init__(describe_exception(original))
        self.original = original
        self.retry_allowed = retry_allowed
        self.retry_hint = retry_hint
        self.error_code = error_code
        self.edge_error_code = edge_error_code


class OrderSendNotCreated(Exception):
    """A transport setup failed before the order crossed the HTTP boundary."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(describe_exception(original))
        self.original = original


# ROB-645: reconcile tool to consult when an order's send outcome is unknown.
# Only live paths have a reconcile tool (KR → kis_live_reconcile_orders,
# US/crypto → live_reconcile_orders). Mock has none, so we never name a phantom.
_LIVE_RECONCILE_TOOL_BY_MARKET = {
    "equity_kr": "kis_live_reconcile_orders",
    "equity_us": "live_reconcile_orders",
    "crypto": "live_reconcile_orders",
}


def _reconcile_tool_for(*, market_type: str, is_mock: bool) -> str | None:
    """Return the reconcile MCP tool that confirms whether an order was accepted."""
    if is_mock:
        return None
    return _LIVE_RECONCILE_TOOL_BY_MARKET.get(market_type)


def _augment_error_for_unknown_outcome(
    base_error: dict[str, Any],
    exc: BaseException,
    *,
    market_type: str,
    is_mock: bool,
) -> dict[str, Any]:
    """ROB-645 — enrich an order error when the send outcome is UNKNOWN.

    A timed-out / network-failed order POST may have reached the broker even
    though no response came back. We no longer retry such sends (retry =
    double-submit), so surface an explicit, non-blank error that tells the caller
    to reconcile — never to re-send. Anything that is not a send-time
    outcome-unknown failure (a definitive rejection, or a pre-send read timeout)
    is left unchanged: no order was created.
    """
    if isinstance(exc, OrderSendNotCreated):
        enriched = dict(base_error)
        enriched["retry_allowed"] = True
        enriched["error"] = (
            "주문 전송 전 실패: "
            f"{describe_exception(exc.original)}. 주문이 생성되지 않아 재시도할 수 있습니다."
        )
        return enriched
    if not isinstance(exc, OrderSendOutcomeUnknown):
        return base_error

    reconcile_tool = _reconcile_tool_for(market_type=market_type, is_mock=is_mock)
    reason = describe_exception(exc.original)
    if reconcile_tool:
        confirm_hint = f"{reconcile_tool} 도구로 실제 접수 여부를 확인하세요."
    else:
        confirm_hint = "브로커에서 실제 주문 상태를 확인하세요."

    enriched = dict(base_error)
    enriched["outcome_unknown"] = True
    enriched["reconcile_tool"] = reconcile_tool
    error_code = getattr(exc, "error_code", None)
    if isinstance(error_code, str) and error_code:
        enriched["error_code"] = error_code
    edge_error_code = getattr(exc, "edge_error_code", None)
    if isinstance(edge_error_code, str) and edge_error_code:
        enriched["edge_error_code"] = edge_error_code
    if getattr(exc, "retry_allowed", False):
        enriched["retry_allowed"] = True
        retry_hint = getattr(exc, "retry_hint", None) or (
            "전송 intent가 해제되어 재시도할 수 있습니다."
        )
        enriched["error"] = f"주문 전송 실패: {reason}. {retry_hint}"
        return enriched
    enriched["error"] = (
        f"주문 접수 여부 불확실 (전송 실패: {reason}). 재전송하지 말고 {confirm_hint}"
    )
    return enriched


async def _place_order_impl(
    symbol: str,
    side: Literal["buy", "sell"],
    market: str | None = None,
    order_type: Literal["limit", "market"] = "limit",
    quantity: float | None = None,
    price: float | None = None,
    amount: float | None = None,
    dry_run: bool = True,
    reason: str = "",
    exit_reason: str | None = None,
    thesis: str | None = None,
    strategy: str | None = None,
    target_price: float | None = None,
    stop_loss: float | None = None,
    min_hold_days: int | None = None,
    notes: str | None = None,
    indicators_snapshot: dict[str, Any] | None = None,
    defensive_trim: bool = False,
    approval_issue_id: str | None = None,
    exit_intent: str | None = None,
    retrospective_id: int | None = None,
    is_mock: bool = False,
    scalping_exit: bool = False,
    scalping_strategy_id: str | None = None,
    scalping_exit_reason: str | None = None,
    correlation_id: str | None = None,
    report_item_uuid: str | None = None,
    proposal_flow: bool = False,
    proposal_account_mode: str | None = None,
    approval_hash: str | None = None,
    rung: str | int | None = None,
    mirror_cohort: str | None = None,
    mirror_source_bucket: str | None = None,
    client_order_id: str | None = None,
    cash_funding_target: dict[str, Any] | None = None,
    cash_funding_shortfall: Decimal | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
    on_broker_completed: Callable[[Any], Awaitable[None]] | None = None,
    send_outcome: OrderSendOutcomeTracker | None = None,
    reserve_mock_derived_idempotency: bool = False,
    prevalidated_wire: PrevalidatedCryptoWire | None = None,
) -> dict[str, Any]:
    received_at = time.perf_counter()
    symbol, side_lower, order_type_lower = _validate_inputs(
        symbol,
        side,
        order_type,
        price,
        amount,
        quantity,
    )

    market_type, normalized_symbol = _resolve_market_type(symbol, market)
    source_map = {"crypto": "upbit", "equity_kr": "kis", "equity_us": "kis"}
    source = source_map[market_type]

    # The classifier bounds the exact parking tuple's notional with its caps;
    # preview bounds the marketable limit price with its fixed premium band.
    # Keep those dimensions independently bounded, and carry the price-side
    # allowance into preview only when the proposal revalidation binding has
    # supplied the pinned account mode. Direct order tools and every other
    # proposal continue to reject a buy limit above the fresh quote here.
    allow_marketable_parking_buy = (
        proposal_flow
        and not is_mock
        and side_lower == "buy"
        and order_type_lower == "limit"
        and parking_scope(
            symbol=normalized_symbol,
            account_mode=proposal_account_mode,
            market=market_type,
        )
        is not None
    )

    def _order_error(message: str) -> dict[str, Any]:
        return _build_order_error(message, source, normalized_symbol, market_type)

    if parking_sell_ctx is not None and not (
        proposal_flow
        and not is_mock
        and exit_intent is None
        and parking_sell_ctx.matches(
            symbol=normalized_symbol,
            market=market_type,
            account_mode=proposal_account_mode,
            side=side_lower,
            order_type=order_type_lower,
            quantity=quantity,
            price=price,
        )
    ):
        return _order_error("parking_sell_binding_invalid")

    if client_order_id is not None and (
        not isinstance(client_order_id, str)
        or not client_order_id.strip()
        or len(client_order_id) > 40
    ):
        return _order_error(
            "client_order_id must be non-blank and at most 40 characters"
        )

    # Validate buy order journal requirements before any external API calls.
    # Skipped for KIS mock: mock orders write to kis_mock_order_ledger and
    # never create a TradeJournal, so thesis/strategy are optional.
    if not is_mock:
        try:
            _validate_buy_journal_requirements(
                side=side_lower,
                dry_run=dry_run,
                thesis=thesis,
                strategy=strategy,
            )
        except ValueError as e:
            return {
                "success": False,
                "error": str(e),
                "source": "upbit" if market_type == "crypto" else "kis",
                "symbol": normalized_symbol,
                "instrument_type": market_type,
            }

    if market_type == "crypto" and is_mock:
        return _order_error(_MOCK_CRYPTO_ERROR)

    if exit_intent not in (None, "loss_cut", CASH_FUNDING_EXIT_INTENT):
        return _order_error(
            f"unknown exit_intent {exit_intent!r} (only 'loss_cut' or 'cash_funding')"
        )
    if exit_intent == CASH_FUNDING_EXIT_INTENT and not proposal_flow:
        return _order_error(
            "cash_funding_direct_path_disabled_use_order_proposal_create"
        )
    if exit_intent == "loss_cut" and defensive_trim:
        return _order_error("loss_cut and defensive_trim are mutually exclusive")
    if exit_intent == CASH_FUNDING_EXIT_INTENT and defensive_trim:
        return _order_error("cash_funding and defensive_trim are mutually exclusive")

    loss_cut_ctx: ov.LossCutContext | None = None
    if exit_intent == "loss_cut":
        loss_cut_ctx, loss_cut_errors = await ov._validate_loss_cut_preconditions(
            exit_intent=exit_intent,
            retrospective_id=retrospective_id,
            exit_reason=exit_reason,
            approval_issue_id=approval_issue_id,
            side=side_lower,
            order_type=order_type_lower,
            is_mock=is_mock,
            symbol=normalized_symbol,
            proposal_flow=proposal_flow,
        )
        if loss_cut_errors:
            return {
                "success": False,
                "error": "loss_cut_preconditions_failed",
                "violations": loss_cut_errors,
                "source": source,
                "symbol": normalized_symbol,
                "instrument_type": market_type,
            }

    try:
        defensive_trim_ctx = await _validate_defensive_trim_preconditions(
            defensive_trim=defensive_trim,
            approval_issue_id=approval_issue_id,
            side=side_lower,
            order_type=order_type_lower,
        )
    except ValueError as e:
        return _order_error(str(e))

    try:
        scalping_exit_ctx = _resolve_scalping_exit_context(
            scalping_exit=scalping_exit,
            strategy_id=scalping_strategy_id,
            reason=scalping_exit_reason,
            side=side_lower,
            order_type=order_type_lower,
            is_mock=is_mock,
        )
    except ValueError as e:
        return _order_error(str(e))

    # Check stop-loss cooldown for crypto buys
    if side_lower == "buy" and market_type == "crypto":
        cooldown_service = _get_crypto_trade_cooldown_service()
        if await cooldown_service.is_in_cooldown(normalized_symbol):
            return _order_error(
                "Symbol is in stop-loss cooldown until re-entry window expires"
            )

    board_intent_key: str | None = None

    async def _board_duplicate_error() -> dict[str, Any] | None:
        if board_intent_key is None or send_outcome is None:
            return None
        existing_id = await _mock_order_intent_id(board_intent_key)
        if existing_id is None:
            return None
        send_outcome.duplicate_intent_key = board_intent_key
        send_outcome.duplicate_intent_id = existing_id
        return _order_error(
            _duplicate_order_intent_message("kis_mock", is_mirror=False)
        )

    try:
        mock_key_time = None
        idempotency_key = client_order_id
        if (
            is_mock
            and not dry_run
            and reserve_mock_derived_idempotency
            and send_outcome is not None
            and client_order_id is None
            and mirror_cohort != "mock_counterfactual"
            and order_type_lower == "limit"
            and quantity is not None
            and price is not None
            and amount is None
            and market_type in ("equity_kr", "equity_us")
        ):
            # Explicit limit terms are already known. A repeat must not
            # depend on the position, quote, or cash left by its first send.
            mock_key_time = now_kst()
            board_intent_key = order_approval.derive_client_order_id(
                order_approval.build_order_canonical_payload(
                    market_type=market_type,
                    symbol=normalized_symbol,
                    side=side_lower,
                    order_type=order_type_lower,
                    quantity=str(quantity),
                    price=str(price),
                ),
                market=order_approval.salt_market_for(market_type),
                now=mock_key_time,
                rung=rung,
            )
            idempotency_key = board_intent_key
            duplicate_error = await _board_duplicate_error()
            if duplicate_error is not None:
                return duplicate_error

        current_price = await _fetch_current_price(
            normalized_symbol,
            market_type,
            order_type_lower,
            price,
            require_fresh_quote=(
                allow_marketable_parking_buy
                or parking_sell_ctx is not None
                or (
                    exit_intent == CASH_FUNDING_EXIT_INTENT
                    and side_lower == "sell"
                    and order_type_lower == "limit"
                )
            ),
        )

        # Resolve amount -> quantity for buy orders
        order_quantity, price = _resolve_buy_quantity(
            amount=amount,
            quantity=quantity,
            order_type=order_type_lower,
            market_type=market_type,
            price=price,
            current_price=current_price,
        )

        if order_type_lower == "limit" and order_quantity is None:
            raise CallerInputError("quantity is required for limit orders")

        cash_funding_ctx: ov.CashFundingContext | None = None
        # §S177: creation stored the target and its create-time shortfall;
        # revalidation supplies those trusted values here while this execution
        # boundary repeats the pure classification against a fresh quote.  A
        # cash-funding market sell deliberately receives no token and continues
        # to the established market-loss guard below.
        if exit_intent == CASH_FUNDING_EXIT_INTENT and not (
            side_lower == "sell" and order_type_lower == "market"
        ):
            try:
                cash_quantity = (
                    Decimal(str(order_quantity)) if order_quantity is not None else None
                )
                cash_current_price = Decimal(str(current_price))
            except Exception:  # noqa: BLE001 - classifier fails closed below
                cash_quantity = None
                cash_current_price = None
            cash_verdict = resolve_cash_funding_exemption(
                exit_intent=exit_intent,
                symbol=normalized_symbol,
                account_mode=proposal_account_mode,
                market=market_type,
                side=side_lower,
                order_type=order_type_lower,
                funding_target=parse_funding_target(cash_funding_target),
                quantity=cash_quantity,
                current_price=cash_current_price,
                measured_shortfall=cash_funding_shortfall,
            )
            if not cash_verdict.exempt:
                return _order_error(f"cash_funding_{cash_verdict.reason}")
            cash_funding_ctx = ov.CashFundingContext.from_verdict(cash_verdict)

        # Validate sell-side: holdings, locked, price constraints
        avg_price = 0.0
        if side_lower == "sell":
            order_quantity, avg_price, sell_error = await _validate_sell_side(
                symbol=symbol,
                normalized_symbol=normalized_symbol,
                market_type=market_type,
                quantity=quantity,
                order_type=order_type_lower,
                price=price,
                current_price=current_price,
                order_error_fn=_order_error,
                defensive_trim_ctx=defensive_trim_ctx,
                is_mock=is_mock,
                dry_run=dry_run,
                scalping_exit_ctx=scalping_exit_ctx,
                loss_cut_ctx=loss_cut_ctx,
                cash_funding_ctx=cash_funding_ctx,
                parking_sell_ctx=parking_sell_ctx,
            )
            if sell_error is not None:
                return await _board_duplicate_error() or sell_error

        # Build preview
        try:
            dry_run_result = await _build_preview(
                normalized_symbol=normalized_symbol,
                side=side_lower,
                order_type=order_type_lower,
                order_quantity=order_quantity,
                price=price,
                current_price=current_price,
                market_type=market_type,
                defensive_trim_ctx=defensive_trim_ctx,
                is_mock=is_mock,
                scalping_exit_ctx=scalping_exit_ctx,
                loss_cut_ctx=loss_cut_ctx,
                cash_funding_ctx=cash_funding_ctx,
                parking_sell_ctx=parking_sell_ctx,
                allow_marketable_parking_buy=allow_marketable_parking_buy,
            )
        except ValueError as preview_exc:
            preview_error = str(preview_exc) or preview_exc.__class__.__name__
            return await _board_duplicate_error() or _order_error(
                f"Order preview failed: {preview_error}"
            )

        order_amount = _to_float(dry_run_result.get("estimated_value"), default=0.0)

        # ROB-653 P6-B — bind previewed↔placed content with an approval hash.
        # Canonical uses post-normalization wire values (tick-snap, amount→qty).
        canonical = order_approval.build_order_canonical_payload(
            market_type=market_type,
            symbol=normalized_symbol,
            side=side_lower,
            order_type=order_type_lower,
            quantity=None if order_quantity is None else str(order_quantity),
            price=None if price is None else str(price),
        )
        # Balance pre-check for buy orders
        balance_warning: str | None = None
        balance_error: dict[str, Any] | None = None
        if side_lower == "buy":
            balance_warning, balance_error = await _check_balance_and_warn(
                market_type=market_type,
                normalized_symbol=normalized_symbol,
                side=side_lower,
                order_amount=order_amount,
                dry_run=dry_run,
                order_error_fn=_order_error,
                is_mock=is_mock,
            )

        if balance_error is not None:
            # A concurrent send may reserve the order during a mutable check.
            duplicate_error = await _board_duplicate_error()
            if duplicate_error is not None:
                return duplicate_error
            # ROB-625 — dry_run도 잔액부족을 차단하되 프리뷰 본문은 유지한다.
            # (dry_run에서 balance_error가 set되는 경우는 잔액부족 분기뿐: mock 미지원/
            #  조회불가 등은 (warning, None)으로 반환되어 balance_warning 경로로 빠진다.)
            if dry_run:
                return _build_dry_run_blocked_response(dry_run_result, balance_error)
            return balance_error

        if side_lower == "buy":
            mkt_mapped = "kr"
            if market_type == "equity_us":
                mkt_mapped = "us"
            elif market_type == "crypto":
                mkt_mapped = "crypto"

            cur_mapped = "KRW" if market_type != "equity_us" else "USD"

            sector_conc = await evaluate_sector_concentration(
                symbol=normalized_symbol,
                market=mkt_mapped,
                order_estimated_value=dry_run_result.get("estimated_value"),
                order_currency=cur_mapped,
                # ROB-646 Finding 1: whole-portfolio scope (no account/market
                # filter) so KIS and Toss buy paths measure the same denominator.
                account_ctx={"is_mock": is_mock},
            )
            dry_run_result["sector_concentration"] = sector_conc
            if sector_conc.get("verdict") == "over" and not balance_warning:
                balance_warning = sector_conc.get("warning")

        now = mock_key_time or now_kst()
        idempotency_key = idempotency_key or order_approval.derive_client_order_id(
            canonical,
            market=order_approval.salt_market_for(market_type),
            now=now,
            rung=rung,
        )

        # Dry-run exit — the preview emits the approval token operators pass back.
        if dry_run:
            preview_resp = _build_dry_run_response(dry_run_result, balance_warning)
            preview_resp["approval_hash"] = order_approval.encode_approval_token(
                canonical, now=now
            )
            preview_resp["approval_expires_at"] = (
                (now + timedelta(seconds=order_approval.APPROVAL_TTL_SECONDS))
                .astimezone(KST)
                .isoformat()
            )
            preview_resp["idempotency_key"] = idempotency_key
            return preview_resp

        attempt_hook = None
        try:
            from app.mcp_server.tooling.orders_toss_variants import (
                _order_proposal_context,
            )
            from app.services.decision_evidence import (
                AttemptSendHook,
                begin_order_attempt,
                finish_order_attempt,
                observation_session,
            )

            if not is_mock:
                context = _order_proposal_context.get()
                attempt_id = await begin_order_attempt(
                    observation_session,
                    account_mode="upbit" if market_type == "crypto" else "kis_live",
                    market=market_type,
                    symbol=normalized_symbol,
                    side=side_lower,
                    strategy=strategy,
                    send_key=idempotency_key,
                    proposal_id=context.proposal_id if context else None,
                    rung_index=context.rung_index if context else None,
                    decision_id=context.decision_id if context else None,
                    proposal_flow=proposal_flow,
                )
                attempt_hook = AttemptSendHook(pre_send_hook)
                attempt_hook.attempt_id = attempt_id
        except Exception:  # noqa: BLE001 - observation setup never gates orders
            logger.error("decision_order_evidence reason=attempt_setup_failed")
        try:
            # Live send — approval-hash gate (valid hash = confirm).
            mode = getattr(settings, "order_approval_hash_mode", "optional")

            # ROB-800 — loss_cut is fail-closed on the approval hash regardless of
            # ORDER_APPROVAL_HASH_MODE. The operator must preview the exact order
            # (dry_run=True) and pass the returned hash back: a missing hash is
            # rejected, and a present-but-invalid/expired hash is verified and
            # rejected even when mode="off" (which would otherwise skip verification).
            if loss_cut_ctx is not None:
                if approval_hash is None:
                    err = _order_error(
                        "loss_cut live send requires approval_hash "
                        "(re-run dry_run=True and pass the returned approval_hash)"
                    )
                    err["error_code"] = "loss_cut_approval_hash_required"
                    return err
                verdict = order_approval.verify_approval_token(
                    approval_hash, canonical, now=now
                )
                if not verdict.ok:
                    err = _order_error(verdict.message or "approval_hash invalid")
                    err["error_code"] = verdict.error_code
                    if verdict.diff is not None:
                        err["diff"] = verdict.diff
                    return err
            elif mode != "off":
                if approval_hash is not None:
                    verdict = order_approval.verify_approval_token(
                        approval_hash, canonical, now=now
                    )
                    if not verdict.ok:
                        err = _order_error(verdict.message or "approval_hash invalid")
                        err["error_code"] = verdict.error_code
                        if verdict.diff is not None:
                            err["diff"] = verdict.diff
                        return err
                elif mode == "required" and not is_mock:
                    # ROB-659: required-mode fail-close is scoped to LIVE orders only.
                    # Mock scalping / watch auto-execute / kis_mock callers can't mint
                    # an approval_hash, so gating them would break internal automation
                    # loops when the operator flips ORDER_APPROVAL_HASH_MODE=required.
                    # The live ScreenerService REST path remains the rollout gate — see
                    # docs/runbooks/order-approval-hash.md §6 (required-mode cutover).
                    err = _order_error(
                        "approval_hash is required (ORDER_APPROVAL_HASH_MODE=required). "
                        "Re-run with dry_run=True and pass the returned approval_hash."
                    )
                    err["error_code"] = "approval_hash_required"
                    return err
                elif mode == "warn":
                    logger.warning(
                        "place_order without approval_hash (mode=warn) symbol=%s side=%s",
                        normalized_symbol,
                        side_lower,
                    )

            approval_digest = (
                order_approval.derive_approval_digest(canonical)
                if (mode != "off" or loss_cut_ctx is not None)
                else None
            )

            # Public rung orders are separate decisions even when their terms match.
            attribution_correlation_id = correlation_id
            if (
                is_mock
                and reserve_mock_derived_idempotency
                and correlation_id is None
                and rung is not None
                and str(rung)
            ):
                rung_discriminator = int.from_bytes(
                    hashlib.sha256(str(rung).encode("utf-8")).digest(), "big"
                )
                attribution_correlation_id = mint_correlation_id(
                    symbol=normalized_symbol,
                    side=side_lower,
                    price=_to_float(dry_run_result.get("price"), default=0.0),
                    quantity=_to_float(dry_run_result.get("quantity"), default=0.0),
                    kst_trade_day=now.astimezone(KST).strftime("%Y-%m-%d"),
                    rung=rung_discriminator,
                )

            # Real execution
            execution_result = await _execute_and_record(
                normalized_symbol=normalized_symbol,
                side=side_lower,
                order_type=order_type_lower,
                order_quantity=order_quantity,
                price=price,
                market_type=market_type,
                current_price=current_price,
                avg_price=avg_price,
                dry_run_result=dry_run_result,
                order_amount=order_amount,
                reason=reason,
                exit_reason=exit_reason,
                exit_intent=exit_intent,
                thesis=thesis,
                strategy=strategy,
                target_price=target_price,
                stop_loss=stop_loss,
                min_hold_days=min_hold_days,
                notes=notes,
                indicators_snapshot=indicators_snapshot,
                defensive_trim_ctx=defensive_trim_ctx,
                order_error_fn=_order_error,
                is_mock=is_mock,
                correlation_id=attribution_correlation_id,
                report_item_uuid=_coerce_report_item_uuid(report_item_uuid),
                approval_hash_digest=approval_digest,
                received_at=received_at,
                idempotency_key=idempotency_key,
                mirror_cohort=mirror_cohort,
                mirror_source_bucket=mirror_source_bucket,
                pre_send_hook=attempt_hook
                if attempt_hook is not None
                else pre_send_hook,
                **(
                    {"on_broker_completed": on_broker_completed}
                    if on_broker_completed is not None
                    else {}
                ),
                send_outcome=send_outcome,
                **(
                    {"prevalidated_wire": prevalidated_wire}
                    if prevalidated_wire is not None
                    else {}
                ),
                **(
                    {
                        "reserve_mock_idempotency": (
                            client_order_id is not None
                            or reserve_mock_derived_idempotency
                        ),
                        "mock_key_was_supplied": client_order_id is not None,
                        "mock_rung": rung,
                    }
                    if is_mock
                    else {}
                ),
            )
            # ROB-1460: a proposal-flow buy is recorded by revalidation, which has
            # the proposal's stated stop. A mock order has no plan.
            if (
                not proposal_flow
                and not is_mock
                and side_lower == "buy"
                and execution_result.get("success") is True
            ):
                await record_buy_exit_plan(
                    account_mode="upbit" if market_type == "crypto" else "kis_live",
                    market=market_type,
                    symbol=normalized_symbol,
                    price=price if price is not None else current_price,
                    quantity=order_quantity,
                    now=datetime.datetime.now(datetime.UTC),
                )
            return execution_result
        finally:
            if (
                attempt_hook is not None
                and attempt_hook.attempt_id is not None
                and attempt_hook.post_count == 0
            ):
                try:
                    await finish_order_attempt(
                        observation_session,
                        attempt_hook.attempt_id,
                        "proven_not_sent",
                    )
                except Exception:  # noqa: BLE001 - keep the original refusal
                    logger.error("decision_order_evidence reason=outcome_setup_failed")
    except Exception as exc:
        logger.exception(
            "place_order execution failed (symbol=%s side=%s market=%s): %s",
            normalized_symbol,
            side_lower,
            market_type,
            exc,
        )
        if not (is_mock and dry_run):
            await _record_order_history(
                symbol=normalized_symbol,
                side=side_lower,
                order_type=order_type_lower,
                quantity=quantity,
                price=price,
                amount=0,
                reason=reason,
                dry_run=True,
                error=describe_exception(exc),
                defensive_trim=defensive_trim_ctx is not None,
                approval_issue_id=(
                    defensive_trim_ctx.approval_issue_id if defensive_trim_ctx else None
                ),
                requester_agent_id=(
                    defensive_trim_ctx.requester_agent_id
                    if defensive_trim_ctx
                    else None
                ),
                caller_source=get_caller_source() if defensive_trim_ctx else None,
            )
        # ROB-645: a timed-out order send has an unknown outcome — tell the caller
        # to reconcile instead of re-sending (order retries are disabled).
        base_error = _order_error(describe_exception(exc))
        if market_type == "crypto" and prevalidated_wire is not None:
            if code := _upbit_no_create_code(exc, side_lower):
                base_error["upbit_create_rejection"] = code
        if isinstance(exc, BrokerEdgeNotCreated):
            base_error["error_code"] = exc.error_code
        elif isinstance(exc, ValueError) and str(exc) == "quote_unavailable":
            base_error["error_code"] = "quote_unavailable"
        return _augment_error_for_unknown_outcome(
            base_error, exc, market_type=market_type, is_mock=is_mock
        )


__all__ = [
    "_calculate_date_range",
    "_normalize_market_type_to_external",
    "_get_current_price_for_order",
    "_get_holdings_for_order",
    "_get_balance_for_order",
    "_record_order_history",
    "_preview_order",
    "_execute_order",
    "_place_order_impl",
    "_close_journals_on_sell",
    "_create_trade_journal_for_buy",
    "_link_journal_to_fill",
    "_order_session_factory",
    "_save_order_fill",
    "_validate_buy_journal_requirements",
    "_append_journal_warning",
    "_get_crypto_trade_cooldown_service",
    "CRYPTO_STOP_LOSS_PCT",
]

"""Order modify/cancel normalization helpers."""

from __future__ import annotations

import datetime
import hashlib
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

import app.services.brokers.upbit.client as upbit_service
from app.core.config import settings
from app.core.symbol import to_db_symbol
from app.core.timezone import now_kst
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tick_size import adjust_tick_size_kr
from app.mcp_server.tooling.order_execution import (
    _normalize_market_type_to_external,
)
from app.mcp_server.tooling.order_validation import (
    _get_holdings_for_order,
)
from app.mcp_server.tooling.shared import logger
from app.mcp_server.tooling.shared import (
    parse_holdings_market_filter as _parse_holdings_market_filter,
)
from app.mcp_server.tooling.shared import (
    resolve_market_type as _resolve_market_type,
)
from app.mcp_server.tooling.shared import to_float as _to_float
from app.monitoring.sentry import record_order_performance
from app.services.brokers.kis.client import KISClient
from app.services.brokers.kis.live_order_expiry import (
    kr_day_order_expiry,
    parse_kis_ordered_at,
    row_has_cancel_evidence,
)
from app.services.brokers.kis.overseas_orders import _normalize_kis_exchange_code
from app.services.kr_symbol_universe_service import get_kr_security_type
from app.services.protected_quantity_service import (
    ProtectionStateUnavailable,
    attach_live_sell_lease_cleanup_warning,
    prepare_live_sell_lease,
    release_live_sell_lease_preserving_outcome,
)
from app.services.us_symbol_universe_service import get_us_exchange_by_symbol


def _create_kis_client(*, is_mock: bool) -> KISClient:
    if is_mock:
        return KISClient(is_mock=True)
    return KISClient()


async def _kr_security_type_or_none(symbol: str) -> str | None:
    """Return trusted KR classification, preserving stock ticks on lookup failure."""
    try:
        return await get_kr_security_type(symbol)
    except Exception as exc:  # noqa: BLE001 - existing stock path is conservative
        logger.warning(
            "KR tick classification unavailable; using stock fallback: symbol=%s error=%s",
            symbol,
            type(exc).__name__,
        )
        return None


def _map_upbit_state(state: str, filled: float, remaining: float) -> str:
    if state == "wait":
        return "pending"
    if state == "done":
        if filled > 0:
            return "filled"
        return "cancelled"
    if state == "cancelled":
        return "cancelled"
    return "partial"


def _normalize_upbit_order(order: dict[str, Any]) -> dict[str, Any]:
    side_code = order.get("side", "")
    side = "buy" if side_code == "bid" else "sell"

    state = order.get("state", "")
    remaining = float(order.get("remaining_volume", 0) or 0)
    filled = float(order.get("executed_volume", 0) or 0)
    ordered = remaining + filled

    ordered_price = float(order.get("price", 0) or 0)
    filled_price = float(order.get("avg_price", 0) or 0)
    status = _map_upbit_state(state, filled, remaining)

    return {
        "order_id": order.get("uuid", ""),
        "symbol": order.get("market", ""),
        "side": side,
        "status": status,
        "ordered_qty": ordered,
        "filled_qty": filled,
        "remaining_qty": remaining,
        "ordered_price": ordered_price,
        "filled_avg_price": filled_price,
        "ordered_at": order.get("created_at", ""),
        "filled_at": order.get("done_at", ""),
        "currency": "KRW",
    }


def _get_kis_field(order: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = order.get(key)
        if value:
            return value
    return default


def _extract_kis_order_number(order: dict[str, Any]) -> str:
    value = _get_kis_field(
        order,
        "odno",
        "ODNO",
        "ord_no",
        "ORD_NO",
        "orgn_odno",
        "ORGN_ODNO",
        default="",
    )
    if value is None:
        return ""
    return str(value).strip()


def _build_temp_kr_order_id(
    *,
    symbol: str,
    side: str,
    ordered_price: int,
    ordered_qty: int,
    ordered_at: str,
) -> str:
    raw = "|".join(
        [symbol, side, str(ordered_price), str(ordered_qty), ordered_at.strip()]
    )
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12].upper()
    return f"TEMP_KR_{digest}"


def _map_kis_status(
    ordered: int,
    filled: int,
    remaining: int,
    status_name: str | None,
    *,
    cancel_evidence: bool = False,
) -> str:
    normalized_name = str(status_name or "").strip()

    # Explicit cancel evidence is authoritative at any point. ROB-665: the real
    # broker signal is cancel_evidence (cncl_yn / '취소' side name); the legacy
    # `prcs_stat_name == "주문취소"` key does not exist on live responses.
    if cancel_evidence or normalized_name == "주문취소":
        return "cancelled"
    # ROB-657: nothing filled and nothing left to modify/cancel
    # (정정취소가능수량 0) means the order is dead (EOD expiry / reject).
    # KIS ledger truth is "alive iff rmn_qty > 0", so this wins over a
    # stale '접수' status name that TTTC8036R may still carry.
    if ordered > 0 and filled == 0 and remaining <= 0:
        return "expired"
    if normalized_name in ("접수", "주문접수"):
        return "pending"
    if normalized_name == "체결":
        if filled > 0 and remaining > 0:
            return "partial"
        return "filled"
    if normalized_name == "미체결":
        return "pending"

    if filled > 0 and remaining <= 0:
        return "filled"
    if filled > 0 and remaining > 0:
        return "partial"
    return "pending"


_US_DAY_ORDER_REASON = "us_day_order"


def _kr_history_expiry_reason(*, ordered_at: str, side: str) -> str | None:
    """Categorical session×side expiry reason for a KR order-history row.

    Read-path classification only (no 15:30 downgrade — that is a live send-path
    decision). Returns None when ``ordered_at`` cannot be parsed.
    """
    accepted_at = parse_kis_ordered_at(ordered_at)
    if accepted_at is None:
        return None
    return kr_day_order_expiry(accepted_at=accepted_at, side=side)[1]


def _normalize_kis_domestic_order(order: dict[str, Any]) -> dict[str, Any]:
    side_code = _get_kis_field(order, "sll_buy_dvsn_cd", "SLL_BUY_DVSN_CD")
    side = "buy" if side_code == "02" else "sell"

    ordered = int(float(_get_kis_field(order, "ord_qty", "ORD_QTY", default=0) or 0))
    filled = int(
        float(
            _get_kis_field(
                order,
                "ccld_qty",
                "CCLD_QTY",
                "tot_ccld_qty",
                "TOT_CCLD_QTY",
                default=0,
            )
            or 0
        )
    )

    remaining = int(
        float(
            _get_kis_field(order, "rmn_qty", "RMN_QTY", default=ordered - filled) or 0
        )
    )

    ordered_price = int(
        float(_get_kis_field(order, "ord_unpr", "ORD_UNPR", default=0) or 0)
    )
    filled_price = int(
        float(
            _get_kis_field(
                order,
                "ccld_unpr",
                "CCLD_UNPR",
                "avg_prvs",
                "AVG_PRVS",
                default=0,
            )
            or 0
        )
    )

    status = _map_kis_status(
        ordered,
        filled,
        remaining,
        _get_kis_field(order, "prcs_stat_name", "PRCS_STAT_NAME"),
        cancel_evidence=row_has_cancel_evidence(order),
    )
    symbol = str(_get_kis_field(order, "pdno", "PDNO"))
    ordered_at = (
        f"{_get_kis_field(order, 'ord_dt', 'ORD_DT')} "
        f"{_get_kis_field(order, 'ord_tmd', 'ORD_TMD')}"
    )
    order_id = _extract_kis_order_number(order)
    if not order_id:
        order_id = _build_temp_kr_order_id(
            symbol=symbol,
            side=side,
            ordered_price=ordered_price,
            ordered_qty=ordered,
            ordered_at=ordered_at,
        )
        logger.warning(
            "Missing order_id for KR order (symbol=%s, side=%s, qty=%s, price=%s, ordered_at=%s), generated %s",
            symbol,
            side,
            ordered,
            ordered_price,
            ordered_at,
            order_id,
        )

    return {
        "order_id": order_id,
        "symbol": symbol,
        "side": side,
        "status": status,
        "is_live": status in ("pending", "partial"),
        "ordered_qty": ordered,
        "filled_qty": filled,
        "remaining_qty": remaining,
        "ordered_price": ordered_price,
        "filled_avg_price": filled_price,
        "ordered_at": ordered_at,
        "filled_at": "",
        "expiry_reason": _kr_history_expiry_reason(ordered_at=ordered_at, side=side),
        "currency": "KRW",
    }


_DEFAULT_US_CANCEL_EXCHANGES = ["NASD", "NYSE", "AMEX"]

# ROB-719 gap A: probe-verified TTTS3035R history depth for KIS overseas
# orders — a 90-day inquiry on 2026-09-25 returned orders dated back to
# 07-17, including expired rows the fixed 7-day window had never reached.
_US_OVERSEAS_HISTORY_DEPTH_DAYS = 90


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    """Remove duplicates while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


async def _build_us_exchange_candidates(symbol: str | None) -> list[str]:
    """Build a list of exchange candidates for US cancel lookups.

    Prioritizes DB lookup result if symbol is provided, then adds
    default exchanges as fallbacks. Results are deduplicated.
    """
    candidates: list[str] = []
    if symbol:
        try:
            db_exchange = await get_us_exchange_by_symbol(symbol)
            candidates.append(_normalize_kis_exchange_code(db_exchange))
        except Exception as exc:
            logger.warning(
                "US exchange lookup failed for cancel: symbol=%s error=%s",
                symbol,
                exc,
            )
    candidates.extend(_DEFAULT_US_CANCEL_EXCHANGES)
    return _dedupe_preserve_order(candidates)


async def _find_us_open_order_by_id(
    kis: KISClient,
    order_id: str,
    symbol: str | None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Find an open order by ID across candidate exchanges.

    Returns:
        Tuple of (order_dict, order_exchange, exchange_candidates).
        order_exchange is extracted from the order payload (ovrs_excg_cd)
        and normalized, falling back to the queried exchange if not present.
    """
    exchange_candidates = await _build_us_exchange_candidates(symbol)
    for exchange in exchange_candidates:
        try:
            open_orders = await kis.inquire_overseas_orders(exchange)
        except Exception as exc:
            logger.warning(
                "US open-order lookup failed: order_id=%s symbol=%s exchange=%s error=%s",
                order_id,
                symbol,
                exchange,
                exc,
            )
            continue

        for order in open_orders:
            if _extract_kis_order_number(order) == order_id:
                # Prefer order payload's exchange over queried exchange
                order_exchange = str(
                    order.get("ovrs_excg_cd") or order.get("OVRS_EXCG_CD") or exchange
                ).strip()
                return order, order_exchange, exchange_candidates

    return None, None, exchange_candidates


async def _find_us_order_in_recent_history(
    kis: KISClient,
    order_id: str,
    symbol: str,
    exchange_candidates: list[str],
    *,
    order_date: datetime.date | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find an order in daily order history when not in open orders.

    Default callers search a narrow recent window (last 7 days) across
    exchange candidates.  ``order_date`` (the ledger row's order/trade date)
    anchors the inquiry window instead: TTTS3035R retains ~90 days of
    overseas history (probe-verified 2026-09-25 — orders back to 07-17 were
    returned for a 90-day inquiry), so a dated row produces evidence even
    weeks after placement.  The anchored window starts one day before the
    order date to absorb broker ``ord_dt`` vs UTC trade-date boundary skew,
    and is bounded by the documented depth and today.

    Post-filters by order_id and symbol since the KIS API's order_number
    parameter is not supported for overseas orders.

    Returns:
        Tuple of (order_dict, order_exchange) or (None, None) if not found.
    """
    from datetime import datetime, timedelta

    end_date = now_kst()
    if order_date is None:
        start_date = end_date - timedelta(days=7)
    else:
        earliest = (
            end_date - timedelta(days=_US_OVERSEAS_HISTORY_DEPTH_DAYS - 1)
        ).date()
        start_day = max(order_date - timedelta(days=1), earliest)
        if start_day > end_date.date():
            start_day = end_date.date()
        start_date = datetime.combine(start_day, datetime.min.time())

    start_str = start_date.strftime("%Y%m%d")
    end_str = end_date.strftime("%Y%m%d")

    for exchange in exchange_candidates:
        try:
            history = await kis.inquire_daily_order_overseas(
                start_date=start_str,
                end_date=end_str,
                symbol="%",  # Get all and filter client-side
                exchange_code=exchange,
            )
        except Exception as exc:
            logger.warning(
                "US history lookup failed: order_id=%s symbol=%s exchange=%s error=%s",
                order_id,
                symbol,
                exchange,
                exc,
            )
            continue

        for order in history:
            if _extract_kis_order_number(order) == order_id:
                # Verify symbol matches to avoid false positives
                order_symbol = _get_kis_field(order, "pdno", "PDNO", default="")
                if to_db_symbol(str(order_symbol)) != to_db_symbol(symbol):
                    continue
                # Prefer order payload's exchange
                order_exchange = str(
                    order.get("ovrs_excg_cd") or order.get("OVRS_EXCG_CD") or exchange
                ).strip()
                return order, order_exchange

    return None, None


def _normalize_kis_overseas_order(order: dict[str, Any]) -> dict[str, Any]:
    side_code = _get_kis_field(order, "sll_buy_dvsn_cd", "SLL_BUY_DVSN_CD")
    side = "buy" if side_code == "02" else "sell"

    ordered = int(
        float(_get_kis_field(order, "ft_ord_qty", "FT_ORD_QTY", default=0) or 0)
    )
    filled = int(
        float(_get_kis_field(order, "ft_ccld_qty", "FT_CCLD_QTY", default=0) or 0)
    )
    # ROB-665 item 4: prefer the broker's 미체결수량 (nccs_qty) — a cancelled
    # unfilled order reports nccs_qty=0, whereas synthesizing ordered-filled
    # kept it pending+is_live. Fall back to ordered-filled when absent.
    nccs_raw = _get_kis_field(order, "nccs_qty", "NCCS_QTY")
    if nccs_raw is not None and str(nccs_raw).strip() != "":
        remaining = int(float(nccs_raw))
    else:
        remaining = ordered - filled

    ordered_price = float(
        _get_kis_field(order, "ft_ord_unpr3", "FT_ORD_UNPR3", default=0) or 0
    )
    filled_price = float(
        _get_kis_field(order, "ft_ccld_unpr3", "FT_CCLD_UNPR3", default=0) or 0
    )

    status = _map_kis_status(
        ordered,
        filled,
        remaining,
        _get_kis_field(order, "prcs_stat_name", "PRCS_STAT_NAME"),
        cancel_evidence=row_has_cancel_evidence(order),
    )

    return {
        "order_id": _extract_kis_order_number(order),
        "symbol": _get_kis_field(order, "pdno", "PDNO"),
        "side": side,
        "status": status,
        "is_live": status in ("pending", "partial"),
        "ordered_qty": ordered,
        "filled_qty": filled,
        "remaining_qty": remaining,
        "ordered_price": ordered_price,
        "filled_avg_price": filled_price,
        "ordered_at": (
            f"{_get_kis_field(order, 'ord_dt', 'ORD_DT')} "
            f"{_get_kis_field(order, 'ord_tmd', 'ORD_TMD')}"
        ),
        "filled_at": "",
        "expiry_reason": _US_DAY_ORDER_REASON,
        "currency": "USD",
    }


def _kis_mock_non_kis_market_error(
    order_id: str, symbol: str | None, market: str | None
) -> dict[str, Any] | None:
    """Prevent KIS mock MCP requests from being routed to another broker."""
    try:
        market_type = _parse_holdings_market_filter(market)
        if symbol:
            try:
                symbol_market, _ = _resolve_market_type(symbol.strip(), None)
            except ValueError:
                if market_type is None:
                    raise
            else:
                if market_type is None or symbol_market == "crypto":
                    market_type = symbol_market
        elif market_type is None and "-" in order_id and len(order_id.strip()) == 36:
            market_type = "crypto"
    except ValueError:
        market_type = "unsupported"
    if market_type is None or market_type in ("equity_kr", "equity_us"):
        return None
    return {
        "success": False,
        "error_code": "kis_mock_non_kis_market",
        "error": "KIS mock orders support only KR and US equity markets.",
        "account_mode": "kis_mock",
    }


def _validate_cancel_inputs(
    order_id: str,
    symbol: str | None,
    market: str | None,
) -> tuple[str, str | None, str]:
    """Validate and resolve cancel order inputs.

    Returns:
        (order_id, symbol, market_type)
    """
    order_id = (order_id or "").strip()
    if not order_id:
        raise CallerInputError("order_id is required")

    symbol = (symbol or "").strip() if symbol else None
    market_type = _parse_holdings_market_filter(market)

    if market_type is None:
        if symbol:
            market_type, _ = _resolve_market_type(symbol, None)
        elif "-" in order_id and len(order_id) == 36:
            market_type = "crypto"
        else:
            raise CallerInputError(
                "market must be specified when symbol is not provided "
                "and order_id is not a UUID"
            )

    return order_id, symbol, market_type


async def _cancel_upbit(
    order_id: str,
    *,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Cancel an Upbit (crypto) order."""
    hook_kw = {"pre_send_hook": pre_send_hook} if pre_send_hook is not None else {}
    results = await upbit_service.cancel_orders(
        [order_id],
        **hook_kw,
    )
    if results and len(results) > 0:
        result = results[0]
        if "error" in result:
            failure = {
                "success": False,
                "order_id": order_id,
                "error": result.get("error"),
            }
            if result.get("upbit_cancel_rejection") == "rate_limited":
                failure["upbit_cancel_rejection"] = "rate_limited"
            return failure
        return {
            "success": True,
            "order_id": order_id,
            "cancelled_at": result.get("created_at", ""),
        }
    return {
        "success": False,
        "order_id": order_id,
        "error": "No result from Upbit",
    }


_KIS_MOCK_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "not available in mock",
    "not supported",
    "unsupported",
    "미지원",
    "tttc8036r",
)


def _is_kis_mock_unsupported(message: str) -> bool:
    """True when a broker error indicates the TR is unsupported in mock mode.

    Conservative: only soft-cancel on these markers. Any other broker error
    (e.g. already-filled, invalid order) is surfaced as a genuine failure.
    The exact marker set is refined after the operator VTTC0013U mock smoke.
    """
    lowered = message.lower()
    return any(marker in lowered for marker in _KIS_MOCK_UNSUPPORTED_MARKERS)


def _kis_mock_known_remainder(resolved: dict[str, Any]) -> int | None:
    from app.services.kis_mock_lifecycle_service import OPEN_LIFECYCLE_STATES

    if resolved.get("lifecycle_state") not in OPEN_LIFECYCLE_STATES:
        return None
    value = resolved.get("remaining_quantity")
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        quantity = Decimal(str(value))
        if (
            quantity.is_finite()
            and quantity > 0
            and quantity == quantity.to_integral_value()
        ):
            return int(quantity)
    except InvalidOperation:
        pass
    return None


async def _cancel_kis_mock_domestic(
    order_id: str,
    symbol: str | None,
    *,
    market_type: str = "equity_kr",
) -> dict[str, Any]:
    """Cancel a ledger-backed KIS mock order, preserving domestic defaults."""
    from app.mcp_server.tooling.kis_mock_ledger import (
        mark_kis_mock_order_cancelled,
        resolve_mock_order_for_cancel,
    )
    from app.services.brokers.edge_client import (
        BrokerEdgeNotCreated,
        BrokerEdgeOutcomeUnknown,
        cancel_kis_mock_command,
        cancel_kis_mock_us_command,
        get_kis_mock_edge_url,
    )

    market = _normalize_market_type_to_external(market_type)
    resolved = await resolve_mock_order_for_cancel(order_id)
    if resolved is None:
        return {
            "success": False,
            "order_id": order_id,
            "error": "kis_mock: order not found in kis_mock_order_ledger",
            "market": market,
        }

    if resolved.get("instrument_type") != market_type:
        return {
            "success": False,
            "order_id": order_id,
            "broker_cancel_confirmed": False,
            "error_code": "kis_mock_ledger_market_mismatch",
            "error": "kis_mock cancel refused: ledger market does not match request",
            "market": market,
        }

    resolved_symbol = symbol or resolved["symbol"]
    orgno = resolved["krx_fwdg_ord_orgno"]
    side = resolved["side"]
    price = int(resolved["price"])

    # ROB-1263 B-6: an unknown remainder is never replaced with a guess. The
    # previous `int(...) or 1` turned "we do not know how much is resting" into
    # a one-share cancel request, which is an invented broker instruction.
    known_remainder = _kis_mock_known_remainder(resolved)
    if known_remainder is None:
        return {
            "success": False,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "reason_code": "claim_followup_not_authorized",
            "claim_released": False,
            "error": "kis_mock cancel not authorized: unknown broker remainder.",
            "market": market,
        }

    # Only edge-created orders carry this durable reverse mapping.  Keeping
    # direct KIS rows on their established path avoids treating a broker order
    # number as an edge command id after an operator enables the opt-in URL.
    edge_url = get_kis_mock_edge_url()
    edge_command_id = resolved.get("edge_command_id")
    if edge_url is not None and isinstance(edge_command_id, str):
        try:
            cancel_command = (
                cancel_kis_mock_us_command
                if market_type == "equity_us"
                else cancel_kis_mock_command
            )
            edge_result = await cancel_command(
                base_url=edge_url,
                command_id=edge_command_id,
            )
        except BrokerEdgeOutcomeUnknown as edge_exc:
            return {
                "success": False,
                "order_id": order_id,
                "symbol": resolved_symbol,
                "broker_cancel_confirmed": False,
                "outcome_unknown": True,
                "error_code": "unknown_pending_reconcile",
                "edge_error_code": edge_exc.error_code,
                "reconciliation_required": True,
                "claim_released": False,
                "error": (
                    "kis_mock edge cancel outcome is unknown; do not retry the "
                    "cancel and reconcile the original order first"
                ),
                "market": market,
            }
        except BrokerEdgeNotCreated as edge_exc:
            return {
                "success": False,
                "order_id": order_id,
                "symbol": resolved_symbol,
                "broker_cancel_confirmed": False,
                "error_code": edge_exc.error_code,
                "claim_released": False,
                "error": "kis_mock edge cancel could not be prepared",
                "market": market,
            }
        except httpx.RequestError:
            return {
                "success": False,
                "order_id": order_id,
                "symbol": resolved_symbol,
                "broker_cancel_confirmed": False,
                "outcome_unknown": True,
                "error_code": "unknown_pending_reconcile",
                "edge_error_code": "edge_transport_error",
                "reconciliation_required": True,
                "claim_released": False,
                "error": (
                    "kis_mock edge cancel transport outcome is unknown; do not "
                    "retry the cancel and reconcile the original order first"
                ),
                "market": market,
            }

        if edge_result["success"]:
            await mark_kis_mock_order_cancelled(
                ledger_id=resolved["ledger_id"],
                broker_confirmed=True,
                detail={
                    "order_no": order_id,
                    "edge_command_id": edge_command_id,
                    "edge_cancel_confirmed": True,
                },
            )
            return {
                "success": True,
                "order_id": order_id,
                "symbol": resolved_symbol,
                "broker_cancel_confirmed": True,
                "edge_command_id": edge_command_id,
                "market": market,
            }

        return {
            "order_id": order_id,
            "symbol": resolved_symbol,
            "claim_released": False,
            "error": (
                "kis_mock edge cancel command was not found; it may already be "
                "terminal, so reconcile the original order before another action"
            ),
            "market": market,
            **edge_result,
        }

    # A configured US edge is the only cancellation route for US commands.
    # Never hide an incomplete edge mapping by falling through to KIS direct.
    if edge_url is not None and market_type == "equity_us":
        return {
            "success": False,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "error_code": "edge_command_id_required",
            "claim_released": False,
            "error": (
                "kis_mock US edge cancel refused: the accepted order has no "
                "edge command id; reconcile before another action"
            ),
            "market": market,
        }

    if not orgno:
        return {
            "success": False,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "reason_code": "claim_followup_not_authorized",
            "claim_released": False,
            "error": (
                "kis_mock cancel not authorized: missing forwarding org number "
                "or unknown broker remainder. The durable claim is retained."
            ),
            "market": market,
        }

    quantity = known_remainder

    async def _soft_cancel(reason: str) -> dict[str, Any]:
        await mark_kis_mock_order_cancelled(
            ledger_id=resolved["ledger_id"],
            broker_confirmed=False,
            detail={"reason": reason, "order_no": order_id},
        )
        return {
            "success": True,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "mock_unsupported": True,
            "soft_cancelled": True,
            # ROB-1263 B-6: a soft cancel is not terminal evidence, so it cannot
            # release the durable send claim for this lineage.
            "terminal_evidence": False,
            "claim_released": False,
            "warning": (
                "kis_mock soft-cancel: ledger marked cancelled but the broker "
                "resting order may still be live; a later fill is reconciled."
            ),
            "market": market,
        }

    try:
        kis = _create_kis_client(is_mock=True)
        result = await kis.cancel_korea_order(
            order_number=order_id,
            stock_code=resolved_symbol,
            quantity=quantity,
            price=price,
            order_type=side,
            krx_fwdg_ord_orgno=orgno,
            is_mock=True,
        )
    except RuntimeError as exc:
        if _is_kis_mock_unsupported(str(exc)):
            return await _soft_cancel(f"broker_unsupported: {exc}")
        return {
            "success": False,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "error": str(exc),
            "market": market,
        }
    except Exception as exc:  # noqa: BLE001 - surface unexpected broker errors
        return {
            "success": False,
            "order_id": order_id,
            "symbol": resolved_symbol,
            "broker_cancel_confirmed": False,
            "error": str(exc),
            "market": market,
        }

    await mark_kis_mock_order_cancelled(
        ledger_id=resolved["ledger_id"],
        broker_confirmed=True,
        detail={"order_no": order_id, "broker_response": result},
    )
    return {
        "success": True,
        "order_id": order_id,
        "symbol": resolved_symbol,
        "broker_cancel_confirmed": True,
        "cancelled_at": result.get("ord_tmd", ""),
        "market": market,
    }


async def _cancel_kis_domestic(
    order_id: str,
    symbol: str | None,
    *,
    is_mock: bool = False,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Cancel a KIS domestic (Korean equity) order."""
    if is_mock:
        return await _cancel_kis_mock_domestic(order_id, symbol)
    if not symbol:
        try:
            kis = _create_kis_client(is_mock=is_mock)
            open_orders = await kis.inquire_korea_orders(is_mock=is_mock)
            for order in open_orders:
                if (
                    str(_get_kis_field(order, "odno", "ODNO", "ord_no", "ORD_NO"))
                    == order_id
                ):
                    symbol = str(_get_kis_field(order, "pdno", "PDNO"))
                    break
        except Exception as exc:
            if is_mock and "mock" in str(exc).lower():
                return {
                    "success": False,
                    "order_id": order_id,
                    "error": "kis_mock: domestic pending-orders inquiry "
                    "(TTTC8036R) is not available in mock mode",
                    "market": _normalize_market_type_to_external("equity_kr"),
                    "mock_unsupported": True,
                }
            return {
                "success": False,
                "order_id": order_id,
                "error": f"Failed to auto-retrieve order details: {exc}",
            }

    if not symbol:
        return {
            "success": False,
            "order_id": order_id,
            "error": "symbol not found in order",
        }

    try:
        kis = _create_kis_client(is_mock=is_mock)
        side_code = "02"
        price = 0
        quantity = 1
        krx_fwdg_ord_orgno = None

        try:
            open_orders = await kis.inquire_korea_orders(is_mock=is_mock)
        except RuntimeError as exc:
            if is_mock and "mock" in str(exc).lower():
                return {
                    "success": False,
                    "order_id": order_id,
                    "error": "kis_mock: domestic pending-orders inquiry "
                    "(TTTC8036R) is not available in mock mode",
                    "market": _normalize_market_type_to_external("equity_kr"),
                    "mock_unsupported": True,
                }
            raise

        for order in open_orders:
            if (
                str(_get_kis_field(order, "odno", "ODNO", "ord_no", "ORD_NO"))
                == order_id
            ):
                side_code = _get_kis_field(
                    order,
                    "sll_buy_dvsn_cd",
                    "SLL_BUY_DVSN_CD",
                    default="02",
                )
                price = int(
                    float(_get_kis_field(order, "ord_unpr", "ORD_UNPR", default=0) or 0)
                )
                remaining_raw = _get_kis_field(
                    order, "rmn_qty", "RMN_QTY", default=None
                )
                if remaining_raw is None:
                    ordered_quantity = float(
                        _get_kis_field(order, "ord_qty", "ORD_QTY", default=0) or 0
                    )
                    filled_quantity = float(
                        _get_kis_field(order, "tot_ccld_qty", "TOT_CCLD_QTY", default=0)
                        or 0
                    )
                    remaining_raw = max(ordered_quantity - filled_quantity, 0)
                quantity = int(float(remaining_raw or 0))
                if quantity <= 0:
                    raise RuntimeError("broker order has no remaining quantity")
                orgno_value = _get_kis_field(
                    order,
                    "ord_gno_brno",
                    "ORD_GNO_BRNO",
                    default="",
                )
                if orgno_value:
                    krx_fwdg_ord_orgno = str(orgno_value).strip()
                break

        order_type_str = "buy" if side_code == "02" else "sell"
        hook_kw = {"pre_send_hook": pre_send_hook} if pre_send_hook is not None else {}
        result = await kis.cancel_korea_order(
            order_number=order_id,
            stock_code=symbol,
            quantity=quantity,
            price=price,
            order_type=order_type_str,
            krx_fwdg_ord_orgno=krx_fwdg_ord_orgno,
            is_mock=is_mock,
            **hook_kw,
        )
        return {
            "success": True,
            "order_id": order_id,
            "symbol": symbol,
            "cancelled_at": result.get("ord_tmd", ""),
        }
    except Exception as exc:
        return {
            "success": False,
            "order_id": order_id,
            "symbol": symbol,
            "error": str(exc),
        }


async def _cancel_kis_overseas(
    order_id: str,
    symbol: str | None,
    *,
    is_mock: bool = False,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Cancel a KIS overseas (US equity) order."""
    if is_mock:
        from app.services.brokers.edge_client import get_kis_mock_edge_url

        if get_kis_mock_edge_url() is not None:
            return await _cancel_kis_mock_domestic(
                order_id,
                symbol,
                market_type="equity_us",
            )
        return {
            "success": False,
            "order_id": order_id,
            "error": "kis_mock: overseas pending-orders inquiry (TTTS3018R) is "
            "not available in mock mode",
            "market": _normalize_market_type_to_external("equity_us"),
            "mock_unsupported": True,
        }

    try:
        kis = _create_kis_client(is_mock=is_mock)
        (
            target_order,
            target_exchange,
            exchange_candidates,
        ) = await _find_us_open_order_by_id(kis, order_id, symbol)
        logger.debug(
            "US cancel lookup: order_id=%s symbol=%s checked_exchanges=%s",
            order_id,
            symbol,
            ", ".join(exchange_candidates),
        )

        # If not in open orders, try recent history
        if target_order is None and symbol:
            (
                target_order,
                target_exchange,
            ) = await _find_us_order_in_recent_history(
                kis, order_id, symbol, exchange_candidates
            )

        if target_order is None:
            return {
                "success": False,
                "order_id": order_id,
                "error": (
                    "Order not found in open orders or recent history "
                    f"(checked exchanges: {','.join(exchange_candidates)})"
                ),
                "market": _normalize_market_type_to_external("equity_us"),
            }

        if not symbol:
            symbol = str(_get_kis_field(target_order, "pdno", "PDNO")) or None

        if not symbol:
            return {
                "success": False,
                "order_id": order_id,
                "error": "symbol not found in order",
                "market": _normalize_market_type_to_external("equity_us"),
            }

        # Try to get remaining quantity from open order fields first
        remaining_quantity = int(
            float(_get_kis_field(target_order, "nccs_qty", "NCCS_QTY", default=0) or 0)
        )

        if remaining_quantity > 0:
            quantity = remaining_quantity
        else:
            # Calculate remaining from ordered - filled
            ordered = int(
                float(
                    _get_kis_field(target_order, "ft_ord_qty", "FT_ORD_QTY", default=0)
                    or 0
                )
            )
            filled = int(
                float(
                    _get_kis_field(
                        target_order, "ft_ccld_qty", "FT_CCLD_QTY", default=0
                    )
                    or 0
                )
            )
            quantity = max(ordered - filled, 0)

            if quantity <= 0:
                return {
                    "success": False,
                    "order_id": order_id,
                    "symbol": symbol,
                    "error": "Unable to resolve remaining quantity from open orders or recent history",
                    "market": _normalize_market_type_to_external("equity_us"),
                }

        if quantity <= 0:
            return {
                "success": False,
                "order_id": order_id,
                "symbol": symbol,
                "error": "Unable to resolve cancel quantity from open order",
                "market": _normalize_market_type_to_external("equity_us"),
            }

        # Normalize exchange from order payload or fallback to candidate
        exchange_code = _normalize_kis_exchange_code(
            target_exchange or exchange_candidates[0]
        )
        logger.info(
            "US cancel resolved: order_id=%s symbol=%s checked_exchanges=%s "
            "selected_exchange=%s resolved_quantity=%s",
            order_id,
            symbol,
            ", ".join(exchange_candidates),
            exchange_code,
            quantity,
        )

        hook_kw = {"pre_send_hook": pre_send_hook} if pre_send_hook is not None else {}
        result = await kis.cancel_overseas_order(
            order_number=order_id,
            symbol=symbol,
            exchange_code=exchange_code,
            quantity=quantity,
            **hook_kw,
        )
        return {
            "success": True,
            "order_id": order_id,
            "symbol": symbol,
            "cancelled_at": result.get("ord_tmd", ""),
        }
    except Exception as exc:
        return {
            "success": False,
            "order_id": order_id,
            "symbol": symbol,
            "error": str(exc),
        }


async def cancel_order_impl(
    order_id: str,
    symbol: str | None = None,
    market: str | None = None,
    *,
    is_mock: bool = False,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    order_id, symbol, market_type = _validate_cancel_inputs(order_id, symbol, market)
    started_at = time.perf_counter()
    path = "direct"
    if is_mock:
        from app.services.brokers.edge_client import get_kis_mock_edge_url

        path = "edge" if get_kis_mock_edge_url() else "direct"
    scope = (
        "kis_mock_us"
        if is_mock and market_type == "equity_us"
        else (
            "kis_mock"
            if is_mock
            else "kis_live"
            if market_type != "crypto"
            else "upbit_live"
        )
    )

    try:
        if market_type == "crypto":
            result = await _cancel_upbit(
                order_id,
                pre_send_hook=pre_send_hook,
            )
        elif market_type == "equity_kr":
            result = await _cancel_kis_domestic(
                order_id,
                symbol,
                is_mock=is_mock,
                pre_send_hook=pre_send_hook,
            )
            # ROB-395: an ACK leaves the order eligible for fill reconciliation.
            if not is_mock and result.get("success"):
                from app.services.brokers.kis.domestic_attempt import current_attempt

                attempt = current_attempt()
                if attempt is None or not attempt.e1_live_cancel:
                    from app.mcp_server.tooling.kis_live_ledger import (
                        _record_kis_live_cancel_ack,
                    )

                    await _record_kis_live_cancel_ack(
                        order_id, symbol=result.get("symbol") or symbol
                    )
        elif market_type == "equity_us":
            result = await _cancel_kis_overseas(
                order_id,
                symbol,
                is_mock=is_mock,
                pre_send_hook=pre_send_hook,
            )
        else:
            result = {
                "success": False,
                "order_id": order_id,
                "error": "Unsupported market type",
            }
        try:
            record_order_performance(
                path=path,
                scope=scope,
                broker_ms=(time.perf_counter() - started_at) * 1000,
                total_ms=(time.perf_counter() - started_at) * 1000,
            )
        except Exception:  # noqa: BLE001 - observability must not alter execution
            logger.debug("cancel performance telemetry unavailable", exc_info=True)
        return result
    except Exception as exc:
        return {
            "success": False,
            "order_id": order_id,
            "error": str(exc),
        }


def _validate_modify_inputs(
    order_id: str,
    symbol: str,
    market: str | None,
    new_price: float | None,
    new_quantity: float | None,
) -> tuple[str, str, str, str]:
    """Validate modify order inputs.

    Returns:
        (order_id, symbol, market_type, normalized_symbol)
    """
    if new_price is None and new_quantity is None:
        raise CallerInputError(
            "At least one of new_price or new_quantity must be specified"
        )
    if new_price is not None and new_price <= 0:
        raise CallerInputError("new_price must be a positive number")
    if new_quantity is not None and new_quantity <= 0:
        raise CallerInputError("new_quantity must be a positive number")

    order_id = order_id.strip()
    symbol = symbol.strip()
    market_type, normalized_symbol = _resolve_market_type(symbol, market)
    return order_id, symbol, market_type, normalized_symbol


async def _live_sell_reprice_floor_error(
    *,
    normalized_symbol: str,
    market_type: str,
    side: str,
    new_price: float | None,
) -> str | None:
    """ROB-518: live sell orders must not be repriced below avg_buy * 1.01.

    Placement-time guards do not re-run on modify, so without this check a
    guarded live sell could be repriced into a loss. Callers are live-only
    (mock modifies delegate/return before reaching this). Quantity-only
    modifies (new_price=None) and buy orders introduce no new price risk.
    Unknown cost basis (no holdings row / avg<=0) stays fail-open, matching
    the placement-guard semantics.
    """
    if new_price is None or side != "sell":
        return None
    holdings = await _get_holdings_for_order(
        normalized_symbol, market_type, is_mock=False
    )
    if not holdings:
        return None
    avg_price = _to_float(holdings.get("avg_price"), default=0.0)
    if avg_price <= 0:
        return None
    min_sell_price = avg_price * 1.01
    if float(new_price) < min_sell_price:
        return (
            f"Live sell modify blocked: new price {new_price} below minimum "
            f"(avg_buy_price * 1.01 = {round(min_sell_price, 4)}). "
            "Loss-selling is disabled on live accounts (ROB-518)."
        )
    return None


async def _prepare_kis_live_sell_modify_protection(
    *,
    normalized_symbol: str,
    market_type: str,
    new_quantity: float | int,
) -> tuple[Any | None, dict[str, Any] | None]:
    """G4's live KIS amend guard, held through the broker amend response."""

    market = _normalize_market_type_to_external(market_type)
    try:
        lease = await prepare_live_sell_lease(
            account_scope="kis_live",
            market=market,
            symbol=normalized_symbol,
        )
    except ProtectionStateUnavailable:
        return None, {
            "error": "Protected position state is unavailable; sell modification not sent.",
            "error_code": "protection_state_unavailable",
        }
    if not lease.active:
        return lease, None

    try:
        fresh_holdings = await _get_holdings_for_order(
            normalized_symbol,
            market_type,
            is_mock=False,
        )
    except Exception:  # noqa: BLE001 - fresh broker evidence is mandatory
        fresh_holdings = None
    try:
        decision = await lease.evaluate(
            quantity=new_quantity,
            # Q19 is not verified.  Every KIS amendment therefore uses the
            # conservative new-order rule, including a price-only amendment.
            kind=_kis_live_amend_protection_kind(market_type),
            fresh_broker_sellable=(
                None
                if fresh_holdings is None
                else fresh_holdings.get("broker_sellable_quantity")
            ),
            fresh_broker_held=(
                None if fresh_holdings is None else fresh_holdings.get("total_quantity")
            ),
            sellable_observed=(
                fresh_holdings is not None
                and fresh_holdings.get("sellable_observed") is True
            ),
        )
    except BaseException:
        await lease.release()
        raise
    if decision.allowed:
        return lease, None

    await lease.release()
    error = {"error": "Protected quantity floor blocks this sell modification."}
    if decision.block is not None:
        error.update(decision.block.payload())
    return None, error


def _kis_live_amend_protection_kind(
    market_type: str,
) -> Literal["amend_broker_capped", "amend_uncapped"]:
    """Keep Q19's KR promotion behind its own startup-verified setting.

    Settings rejects the true value in this PR, so production remains on the
    conservative path until a separately approved source/configuration change
    supplies KIS residual-quantity evidence. The branch is intentionally
    present so a future approval cannot accidentally promote KIS KR by editing
    a call site without its explicit verification gate.
    """

    if market_type == "equity_kr" and bool(
        getattr(
            settings,
            "protected_quantity_kis_kr_amend_broker_capped_verified",
            False,
        )
    ):
        return "amend_broker_capped"
    return "amend_uncapped"


def _build_modify_dry_run_response(
    order_id: str,
    normalized_symbol: str,
    market_type: str,
    new_price: float | None,
    new_quantity: float | None,
    dry_run: bool,
) -> dict[str, Any]:
    """Build dry-run preview response for modify order."""
    changes: dict[str, Any] = {
        "price": {"from": None, "to": new_price} if new_price else None,
        "quantity": ({"from": None, "to": new_quantity} if new_quantity else None),
    }
    return {
        "success": True,
        "status": "simulated",
        "order_id": order_id,
        "symbol": normalized_symbol,
        "market": _normalize_market_type_to_external(market_type),
        "changes": changes,
        "method": "dry_run",
        "dry_run": dry_run,
        "message": f"Dry run - Preview changes for order {order_id}",
    }


async def _modify_upbit(
    order_id: str,
    normalized_symbol: str,
    market_type: str,
    new_price: float | None,
    new_quantity: float | None,
    dry_run: bool,
) -> dict[str, Any]:
    """Modify an Upbit (crypto) order via cancel-and-reorder."""
    try:
        original_order = await upbit_service.fetch_order_detail(order_id)

        if original_order.get("state") != "wait":
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": "Order not in wait state (cannot modify non-pending orders)",
                "dry_run": dry_run,
            }
        if original_order.get("ord_type") != "limit":
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": "Only limit orders can be modified (not market orders)",
                "dry_run": dry_run,
            }

        original_price = float(original_order.get("price", 0) or 0)
        original_quantity = float(original_order.get("remaining_volume", 0) or 0)
        final_price = new_price if new_price is not None else original_price
        final_quantity = new_quantity if new_quantity is not None else original_quantity

        # ROB-518 — Upbit modifies are always live (real funds).
        side = "buy" if original_order.get("side") == "bid" else "sell"
        floor_error = await _live_sell_reprice_floor_error(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
            side=side,
            new_price=new_price,
        )
        if floor_error is not None:
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": floor_error,
                "method": "cancel_reorder",
                "dry_run": dry_run,
            }

        result = await upbit_service.cancel_and_reorder(
            order_id, final_price, final_quantity
        )
        changes = {
            "price": {"from": original_price, "to": final_price}
            if final_price != original_price
            else None,
            "quantity": {"from": original_quantity, "to": final_quantity}
            if final_quantity != original_quantity
            else None,
        }

        if result.get("new_order") and "uuid" in result["new_order"]:
            return {
                "success": True,
                "status": "modified",
                "order_id": order_id,
                "new_order_id": result["new_order"]["uuid"],
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "changes": changes,
                "method": "cancel_reorder",
                "dry_run": dry_run,
                "message": "Order modified via cancel and reorder",
            }
        if result.get("reorder_withheld") or result.get("protection_phase"):
            protection_detail = {
                key: result[key]
                for key in (
                    "error_code",
                    "protected_quantity",
                    "broker_sellable",
                    "headroom",
                    "quantity",
                    "protection_phase",
                    "reorder_withheld",
                )
                if key in result
            }
            return {
                "success": False,
                "status": (
                    "cancelled_reorder_withheld"
                    if result.get("reorder_withheld")
                    else "failed"
                ),
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": result.get(
                    "error",
                    "Original order was cancelled; protected replacement was withheld.",
                ),
                "changes": changes,
                "method": "cancel_reorder",
                "dry_run": dry_run,
                **protection_detail,
            }
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error": result.get("cancel_result", {}).get("error", "Unknown error"),
            "changes": changes,
            "method": "cancel_reorder",
            "dry_run": dry_run,
        }
    except Exception as exc:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error": str(exc),
            "changes": None,
            "method": "cancel_reorder",
            "dry_run": dry_run,
        }


async def _modify_kis_mock_domestic(
    order_id: str,
    normalized_symbol: str,
    market_type: str,
    new_price: float | None,
    new_quantity: float | None,
    dry_run: bool,
) -> dict[str, Any]:
    """Modify a KIS *mock* domestic order via the ledger (no TTTC8036R).

    Fail-closed: if the broker rejects VTTC0013U as unsupported in mock, we do
    NOT soft-modify (we cannot honestly claim a resting order was changed).
    Use cancel + re-place instead.
    """
    from app.mcp_server.tooling.kis_mock_ledger import (
        resolve_mock_order_for_cancel,
        update_kis_mock_order_terms,
    )

    market = _normalize_market_type_to_external(market_type)
    resolved = await resolve_mock_order_for_cancel(order_id)
    if resolved is None:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error": "kis_mock: order not found in kis_mock_order_ledger",
            "market": market,
            "dry_run": dry_run,
        }

    if resolved.get("instrument_type") != market_type:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error_code": "kis_mock_ledger_market_mismatch",
            "error": "kis_mock modify refused: ledger market does not match request",
            "market": market,
            "dry_run": dry_run,
        }
    original_quantity = _kis_mock_known_remainder(resolved)
    if original_quantity is None:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error": "kis_mock modify refused: unknown broker remainder",
            "market": market,
            "dry_run": dry_run,
        }

    try:
        ledger_quantity = Decimal(str(resolved["quantity"]))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        ledger_quantity = Decimal("NaN")
    if not ledger_quantity.is_finite() or ledger_quantity < original_quantity:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error": "kis_mock modify refused: unknown broker remainder",
            "market": market,
            "dry_run": dry_run,
        }

    orgno = resolved["krx_fwdg_ord_orgno"]
    side = resolved["side"]
    original_price = int(resolved["price"])
    security_type = await _kr_security_type_or_none(normalized_symbol)
    final_price = int(
        adjust_tick_size_kr(
            float(new_price) if new_price is not None else original_price,
            side,
            security_type,
        )
    )
    final_quantity = (
        int(new_quantity) if new_quantity is not None else original_quantity
    )

    if not orgno:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "mock_unsupported": True,
            "error": "kis_mock: missing krx_fwdg_ord_orgno; use cancel + re-place",
            "market": market,
            "dry_run": dry_run,
        }

    try:
        kis = _create_kis_client(is_mock=True)
        result = await kis.modify_korea_order(
            order_id,
            normalized_symbol,
            final_quantity,
            final_price,
            krx_fwdg_ord_orgno=orgno,
            is_mock=True,
        )
    except RuntimeError as exc:
        if _is_kis_mock_unsupported(str(exc)):
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "mock_unsupported": True,
                "error": (
                    "kis_mock modify unsupported by broker — use cancel + "
                    f"re-place. ({exc})"
                ),
                "market": market,
                "dry_run": dry_run,
            }
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error": str(exc),
            "market": market,
            "dry_run": dry_run,
        }

    if not result.get("odno"):
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "error": "kis_mock modify returned no order number",
            "market": market,
            "dry_run": dry_run,
        }

    await update_kis_mock_order_terms(
        ledger_id=resolved["ledger_id"],
        price=Decimal(str(final_price)),
        quantity=ledger_quantity - original_quantity + final_quantity,
        detail={
            "modified_from_order_no": order_id,
            "modified_to_order_no": result.get("odno"),
        },
        order_no=result["odno"],
    )
    return {
        "success": True,
        "status": "modified",
        "order_id": order_id,
        "new_order_id": result["odno"],
        "symbol": normalized_symbol,
        "market": market,
        "changes": {
            "price": {"from": original_price, "to": final_price}
            if final_price != original_price
            else None,
            "quantity": {"from": original_quantity, "to": final_quantity}
            if final_quantity != original_quantity
            else None,
        },
        "method": "api_modify",
        "dry_run": dry_run,
        "message": "KIS mock order modified via ledger-resolved orgno",
    }


async def _modify_kis_domestic(
    order_id: str,
    normalized_symbol: str,
    market_type: str,
    new_price: float | None,
    new_quantity: float | None,
    dry_run: bool,
    *,
    is_mock: bool = False,
) -> dict[str, Any]:
    """Modify a KIS domestic (Korean equity) order."""
    if is_mock:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error_code": "kis_mock_modify_unavailable",
            "error": "KIS KR mock modification is unavailable pending hk 3745.",
            "dry_run": dry_run,
        }
    try:
        kis = _create_kis_client(is_mock=is_mock)
        try:
            open_orders = await kis.inquire_korea_orders(is_mock=is_mock)
        except RuntimeError as exc:
            if is_mock and "mock" in str(exc).lower():
                return {
                    "success": False,
                    "status": "failed",
                    "order_id": order_id,
                    "symbol": normalized_symbol,
                    "error": "kis_mock: domestic pending-orders inquiry "
                    "(TTTC8036R) is not available in mock mode",
                    "market": _normalize_market_type_to_external(market_type),
                    "mock_unsupported": True,
                    "dry_run": dry_run,
                }
            raise
        target_order = None
        for order in open_orders:
            if (
                str(_get_kis_field(order, "odno", "ODNO", "ord_no", "ORD_NO"))
                == order_id
            ):
                target_order = order
                break

        if not target_order:
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": "Order not found in open orders",
                "dry_run": dry_run,
            }

        original_price = int(
            float(_get_kis_field(target_order, "ord_unpr", "ORD_UNPR", default=0) or 0)
        )
        original_quantity = int(
            float(_get_kis_field(target_order, "ord_qty", "ORD_QTY", default=0) or 0)
        )
        side_code = _get_kis_field(target_order, "sll_buy_dvsn_cd", "SLL_BUY_DVSN_CD")
        side = "buy" if side_code == "02" else "sell"

        # ROB-518 — is_mock delegated above, so this is the live KR path.
        floor_error = await _live_sell_reprice_floor_error(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
            side=side,
            new_price=new_price,
        )
        if floor_error is not None:
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": floor_error,
                "method": "api_modify",
                "dry_run": dry_run,
            }

        final_price_raw = int(new_price) if new_price is not None else original_price
        security_type = await _kr_security_type_or_none(normalized_symbol)
        final_price = int(
            adjust_tick_size_kr(float(final_price_raw), side, security_type)
        )
        final_quantity = (
            int(new_quantity) if new_quantity is not None else original_quantity
        )

        krx_fwdg_ord_orgno = _get_kis_field(
            target_order,
            "ord_gno_brno",
            "ORD_GNO_BRNO",
            default="",
        )
        if krx_fwdg_ord_orgno:
            krx_fwdg_ord_orgno = str(krx_fwdg_ord_orgno).strip()
        else:
            krx_fwdg_ord_orgno = None

        protection_lease: Any | None = None
        if side == "sell":
            (
                protection_lease,
                protection_error,
            ) = await _prepare_kis_live_sell_modify_protection(
                normalized_symbol=normalized_symbol,
                market_type=market_type,
                new_quantity=final_quantity,
            )
            if protection_error is not None:
                return {
                    "success": False,
                    "status": "failed",
                    "order_id": order_id,
                    "symbol": normalized_symbol,
                    "market": _normalize_market_type_to_external(market_type),
                    "method": "api_modify",
                    "dry_run": dry_run,
                    **protection_error,
                }
        try:
            result = await kis.modify_korea_order(
                order_id,
                normalized_symbol,
                final_quantity,
                final_price,
                krx_fwdg_ord_orgno=krx_fwdg_ord_orgno,
                is_mock=is_mock,
            )
        except BaseException:
            if protection_lease is not None:
                await release_live_sell_lease_preserving_outcome(
                    protection_lease,
                    operation="kis_kr_amend",
                    broker_response_observed=False,
                )
            raise
        release_warning = await release_live_sell_lease_preserving_outcome(
            protection_lease,
            operation="kis_kr_amend",
        )
        changes = {
            "price": {"from": original_price, "to": final_price}
            if final_price != original_price
            else None,
            "quantity": {"from": original_quantity, "to": final_quantity}
            if final_quantity != original_quantity
            else None,
        }

        if result.get("odno"):
            return attach_live_sell_lease_cleanup_warning(
                {
                    "success": True,
                    "status": "modified",
                    "order_id": order_id,
                    "new_order_id": result["odno"],
                    "symbol": normalized_symbol,
                    "market": _normalize_market_type_to_external(market_type),
                    "changes": changes,
                    "method": "api_modify",
                    "dry_run": dry_run,
                    "message": "Order modified via KIS API",
                },
                release_warning,
            )
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error": result.get("msg", "Unknown error"),
            "changes": changes,
            "method": "api_modify",
            "dry_run": dry_run,
        }
    except Exception as exc:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error": str(exc),
            "changes": None,
            "method": "api_modify",
            "dry_run": dry_run,
        }


async def _modify_kis_overseas(
    order_id: str,
    normalized_symbol: str,
    market_type: str,
    new_price: float | None,
    new_quantity: float | None,
    dry_run: bool,
    *,
    is_mock: bool = False,
) -> dict[str, Any]:
    """Modify a KIS overseas (US equity) order."""
    if is_mock:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external("equity_us"),
            "error": "kis_mock: overseas pending-orders inquiry (TTTS3018R) is "
            "not available in mock mode",
            "mock_unsupported": True,
            "dry_run": dry_run,
        }

    try:
        kis = _create_kis_client(is_mock=is_mock)
        (
            target_order,
            target_exchange,
            exchange_candidates,
        ) = await _find_us_open_order_by_id(kis, order_id, normalized_symbol)
        logger.debug(
            "US modify lookup: order_id=%s symbol=%s checked_exchanges=%s",
            order_id,
            normalized_symbol,
            ", ".join(exchange_candidates),
        )

        if not target_order:
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": f"Order not found in open orders (checked: {','.join(exchange_candidates)})",
                "dry_run": dry_run,
            }

        original_price = float(
            _get_kis_field(target_order, "ft_ord_unpr3", "FT_ORD_UNPR3", default=0) or 0
        )
        original_quantity = int(
            float(
                _get_kis_field(target_order, "ft_ord_qty", "FT_ORD_QTY", default=0) or 0
            )
        )

        # ROB-518 — mock returns unsupported above, so this is the live US path.
        # Same sll_buy_dvsn_cd convention as _normalize_kis_overseas_order.
        side_code = _get_kis_field(target_order, "sll_buy_dvsn_cd", "SLL_BUY_DVSN_CD")
        side = "buy" if side_code == "02" else "sell"
        floor_error = await _live_sell_reprice_floor_error(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
            side=side,
            new_price=new_price,
        )
        if floor_error is not None:
            return {
                "success": False,
                "status": "failed",
                "order_id": order_id,
                "symbol": normalized_symbol,
                "market": _normalize_market_type_to_external(market_type),
                "error": floor_error,
                "method": "api_modify",
                "dry_run": dry_run,
            }

        exchange_code = target_exchange or exchange_candidates[0]
        logger.info(
            "US modify resolved: order_id=%s symbol=%s "
            "checked_exchanges=%s selected_exchange=%s",
            order_id,
            normalized_symbol,
            ", ".join(exchange_candidates),
            exchange_code,
        )
        final_price = float(new_price) if new_price is not None else original_price
        final_quantity = (
            int(new_quantity) if new_quantity is not None else original_quantity
        )

        protection_lease: Any | None = None
        if side == "sell":
            (
                protection_lease,
                protection_error,
            ) = await _prepare_kis_live_sell_modify_protection(
                normalized_symbol=normalized_symbol,
                market_type=market_type,
                new_quantity=final_quantity,
            )
            if protection_error is not None:
                return {
                    "success": False,
                    "status": "failed",
                    "order_id": order_id,
                    "symbol": normalized_symbol,
                    "market": _normalize_market_type_to_external(market_type),
                    "method": "api_modify",
                    "dry_run": dry_run,
                    **protection_error,
                }
        try:
            result = await kis.modify_overseas_order(
                order_id,
                normalized_symbol,
                exchange_code,
                final_quantity,
                final_price,
            )
        except BaseException:
            if protection_lease is not None:
                await release_live_sell_lease_preserving_outcome(
                    protection_lease,
                    operation="kis_us_amend",
                    broker_response_observed=False,
                )
            raise
        release_warning = await release_live_sell_lease_preserving_outcome(
            protection_lease,
            operation="kis_us_amend",
        )
        changes = {
            "price": {"from": original_price, "to": final_price}
            if final_price != original_price
            else None,
            "quantity": {"from": original_quantity, "to": final_quantity}
            if final_quantity != original_quantity
            else None,
        }

        if result.get("odno"):
            return attach_live_sell_lease_cleanup_warning(
                {
                    "success": True,
                    "status": "modified",
                    "order_id": order_id,
                    "new_order_id": result["odno"],
                    "symbol": normalized_symbol,
                    "market": _normalize_market_type_to_external(market_type),
                    "exchange": exchange_code,
                    "changes": changes,
                    "method": "api_modify",
                    "dry_run": dry_run,
                    "message": "Order modified via KIS API",
                },
                release_warning,
            )
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "exchange": exchange_code,
            "error": result.get("msg", "Unknown error"),
            "changes": changes,
            "method": "api_modify",
            "dry_run": dry_run,
        }
    except Exception as exc:
        return {
            "success": False,
            "status": "failed",
            "order_id": order_id,
            "symbol": normalized_symbol,
            "market": _normalize_market_type_to_external(market_type),
            "error": str(exc),
            "changes": None,
            "method": "api_modify",
            "dry_run": dry_run,
        }


async def modify_order_impl(
    order_id: str,
    symbol: str,
    market: str | None = None,
    new_price: float | None = None,
    new_quantity: float | None = None,
    dry_run: bool = True,
    *,
    is_mock: bool = False,
) -> dict[str, Any]:
    order_id, symbol, market_type, normalized_symbol = _validate_modify_inputs(
        order_id, symbol, market, new_price, new_quantity
    )

    if dry_run:
        return _build_modify_dry_run_response(
            order_id,
            normalized_symbol,
            market_type,
            new_price,
            new_quantity,
            dry_run,
        )

    if market_type == "crypto":
        return await _modify_upbit(
            order_id,
            normalized_symbol,
            market_type,
            new_price,
            new_quantity,
            dry_run,
        )
    if market_type == "equity_kr":
        result = await _modify_kis_domestic(
            order_id,
            normalized_symbol,
            market_type,
            new_price,
            new_quantity,
            dry_run,
            is_mock=is_mock,
        )
        # ROB-395: KIS 정정주문 issues a new odno; re-point the live ledger row so
        # reconcile tracks the replacement instead of orphaning it.
        if not is_mock and result.get("success"):
            from app.mcp_server.tooling.kis_live_ledger import (
                _repoint_ledger_after_modify,
            )

            await _repoint_ledger_after_modify(
                old_order_no=order_id,
                new_order_no=result.get("new_order_id"),
                new_price=new_price,
                new_quantity=new_quantity,
            )
        return result
    if market_type == "equity_us":
        return await _modify_kis_overseas(
            order_id,
            normalized_symbol,
            market_type,
            new_price,
            new_quantity,
            dry_run,
            is_mock=is_mock,
        )

    return {
        "success": False,
        "status": "failed",
        "order_id": order_id,
        "symbol": normalized_symbol,
        "market": _normalize_market_type_to_external(market_type),
        "error": f"modify_order is not supported for market '{market_type}'",
        "dry_run": dry_run,
    }


__all__ = [
    "cancel_order_impl",
    "modify_order_impl",
    "_extract_kis_order_number",
    "_get_kis_field",
    "_normalize_kis_domestic_order",
    "_normalize_kis_overseas_order",
    "_normalize_upbit_order",
]

"""Upbit order-related API functions.

Handles order placement, cancellation, modification, and order queries.
Market data functions remain in client.py.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

import app.services.brokers.upbit.client as _client
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.protected_quantity_service import (
    ProtectionStateUnavailable,
    prepare_live_sell_lease,
    release_live_sell_lease_preserving_outcome,
)

logger = logging.getLogger(__name__)


def _new_order_identifier() -> str:
    """ROB-645: unique client idempotency key for an Upbit order.

    Upbit rejects a reused ``identifier`` for the account, so a resent/duplicate
    order fails instead of double-executing, and the key doubles as a client-side
    handle for order lookup/reconcile. A random uuid4 per order guarantees
    uniqueness; content-based derivation is a later follow-up (ROB-653).
    """
    return str(uuid.uuid4())


async def fetch_open_orders(market: str | None = None) -> list[dict[str, Any]]:
    """체결 대기 중인 주문 목록을 조회합니다.

    Parameters
    ----------
    market : str, optional
        특정 마켓만 조회하려면 마켓 코드 지정 (예: "KRW-BTC")
        None이면 모든 마켓의 주문을 조회

    Returns
    -------
    list[dict]
        체결 대기 중인 주문 목록
    """
    url = f"{_client.UPBIT_REST}/orders"
    params: dict[str, Any] = {}
    if market:
        params["market"] = market
    params["state"] = "wait"

    return await _client._request_with_auth("GET", url, query_params=params)


async def fetch_pending_orders(market: str) -> list[dict[str, Any]]:
    """Read the first page of ordinary and reserved open orders for a market."""
    return await _client._request_with_auth(
        "GET",
        f"{_client.UPBIT_REST}/orders/open",
        query_params={"market": market, "states[]": ["wait", "watch"], "limit": 1},
    )


async def cancel_orders(
    order_uuids: list[str],
    *,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """주문을 취소합니다.

    Parameters
    ----------
    order_uuids : list[str]
        취소할 주문들의 UUID 리스트

    Returns
    -------
    list[dict]
        취소된 주문들의 정보 리스트
    """
    results = []

    for order_uuid in order_uuids:
        url = f"{_client.UPBIT_REST}/order"
        params = {"uuid": order_uuid}

        try:
            if pre_send_hook is None:
                result = await _client._request_with_auth(
                    "DELETE", url, query_params=params
                )
            else:
                result = await _client._request_with_auth(
                    "DELETE",
                    url,
                    query_params=params,
                    pre_send_hook=pre_send_hook,
                )
            results.append(result)
        except PreSendFreshnessError:
            raise
        except Exception as e:
            print(f"주문 {order_uuid} 취소 실패: {e}")
            result = {"uuid": order_uuid, "error": str(e)}
            if isinstance(e, httpx.HTTPStatusError) and (
                e.response.status_code == 429
                and e.request.method == "DELETE"
                and e.request.url == httpx.URL(url, params=params)
            ):
                result["upbit_cancel_rejection"] = "rate_limited"
            results.append(result)

    return results


async def place_sell_order(
    market: str,
    volume: str,
    price: str,
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """지정가 매도 주문을 넣습니다.

    Parameters
    ----------
    market : str
        마켓 코드 (예: "KRW-BTC")
    volume : str
        매도할 수량 (문자열로 전달)
    price : str
        매도 가격 (문자열로 전달)
    identifier : str, optional
        주문 고유 식별자

    Returns
    -------
    dict
        주문 결과 정보
    """
    url = f"{_client.UPBIT_REST}/orders"

    body_params = {
        "market": market,
        "side": "ask",  # 매도
        "volume": volume,
        "price": price,
        "ord_type": "limit",  # 지정가 주문
        "identifier": identifier or _new_order_identifier(),
    }

    if pre_send_hook is None:
        return await _client._request_with_auth("POST", url, body_params=body_params)
    return await _client._request_with_auth(
        "POST",
        url,
        body_params=body_params,
        pre_send_hook=pre_send_hook,
    )


async def place_market_sell_order(
    market: str,
    volume: str,
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """시장가 전량 매도 주문을 넣습니다.

    Parameters
    ----------
    market : str
        마켓 코드 (예: "KRW-BTC")
    volume : str
        매도할 수량 (문자열로 전달, 보유 전량)
    identifier : str, optional
        주문 고유 식별자

    Returns
    -------
    dict
        주문 결과 정보
    """
    url = f"{_client.UPBIT_REST}/orders"

    body_params = {
        "market": market,
        "side": "ask",  # 매도
        "volume": volume,
        "ord_type": "market",  # 시장가 주문 (즉시 체결)
        "identifier": identifier or _new_order_identifier(),
    }

    if pre_send_hook is None:
        return await _client._request_with_auth("POST", url, body_params=body_params)
    return await _client._request_with_auth(
        "POST",
        url,
        body_params=body_params,
        pre_send_hook=pre_send_hook,
    )


async def place_buy_order(
    market: str,
    price: str,
    volume: str | None = None,
    ord_type: str = "limit",
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """매수 주문을 넣습니다.

    Parameters
    ----------
    market : str
        마켓 코드 (예: "KRW-BTC")
    price : str
        매수 가격 (지정가) 또는 매수 금액 (시장가)
    volume : str, optional
        매수할 수량 (지정가일 때 필요)
    ord_type : str, default "limit"
        주문 타입 ("limit": 지정가, "price": 시장가 매수)
    identifier : str, optional
        주문 고유 식별자

    Returns
    -------
    dict
        주문 결과 정보
    """
    url = f"{_client.UPBIT_REST}/orders"

    body_params: dict[str, Any] = {
        "market": market,
        "side": "bid",  # 매수
        "ord_type": ord_type,
        "identifier": identifier or _new_order_identifier(),
    }

    if ord_type == "limit":
        # 지정가 매수: 수량과 가격 모두 필요
        if not volume:
            raise ValueError("지정가 매수는 volume이 필요합니다")
        body_params["volume"] = volume
        body_params["price"] = price
    elif ord_type == "price":
        # 시장가 매수: 매수 금액만 필요
        body_params["price"] = price
    else:
        raise ValueError("ord_type은 'limit' 또는 'price'여야 합니다")

    if pre_send_hook is None:
        return await _client._request_with_auth("POST", url, body_params=body_params)
    return await _client._request_with_auth(
        "POST",
        url,
        body_params=body_params,
        pre_send_hook=pre_send_hook,
    )


async def place_market_buy_order(
    market: str,
    price: str,
    identifier: str | None = None,
    pre_send_hook: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """시장가 매수 주문을 넣습니다 (지정 금액만큼 매수).

    Parameters
    ----------
    market : str
        마켓 코드 (예: "KRW-BTC")
    price : str
        매수할 금액 (문자열로 전달)
    identifier : str, optional
        주문 고유 식별자

    Returns
    -------
    dict
        주문 결과 정보
    """
    return await place_buy_order(
        market,
        price,
        ord_type="price",
        identifier=identifier,
        pre_send_hook=pre_send_hook,
    )


def _format_upbit_time(value: datetime | str) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        raise ValueError("Upbit time parameter must not be empty")
    return text


async def _fresh_upbit_sell_position(
    market: str,
) -> tuple[Any | None, Any | None, bool]:
    """Read raw Upbit S/H for G4 without a portfolio cache or projection."""

    _, separator, currency = market.partition("-")
    if not separator or not currency:
        return None, None, False
    try:
        accounts = await _client.fetch_my_coins()
    except Exception:  # noqa: BLE001 - caller turns missing evidence into a block
        return None, None, False
    for account in accounts:
        if str(account.get("currency", "")).strip().upper() != currency.upper():
            continue
        balance = account.get("balance")
        locked = account.get("locked")
        try:
            held = Decimal(str(balance)) + Decimal(str(locked))
        except (InvalidOperation, TypeError, ValueError):
            return balance, None, True
        return balance, held, True
    return None, None, False


def _protection_hold_result(
    *,
    original_order: dict[str, Any],
    cancel_result: dict[str, Any],
    block: Any,
    phase: str,
    error_code: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Return a safe, explicit no-send result without mutating protection P."""

    detail: dict[str, Any] = {
        "original_order": original_order,
        "cancel_result": cancel_result,
        "new_order": None,
        "protection_phase": phase,
        "reorder_withheld": phase == "post_cancel",
    }
    if phase == "post_cancel":
        detail["error"] = (
            "Original order was cancelled; protected replacement was withheld."
        )
    else:
        detail["error"] = "Protected quantity floor blocks cancellation and reorder."
    if block is not None:
        detail.update(block.payload())
    elif isinstance(error_code or cancel_result.get("error_code"), str):
        # Q15 has no arithmetic block object, but callers must still receive
        # the closed fail-closed reason rather than a misleading floor error.
        detail["error_code"] = error_code or cancel_result["error_code"]
        if message is not None:
            detail["error"] = message
        elif isinstance(cancel_result.get("error"), str):
            detail["error"] = cancel_result["error"]
    return detail


async def fetch_closed_orders(
    market: str | None = None,
    limit: int = 100,
    states: list[str] | None = None,
    order_by: str = "desc",
    start_time: datetime | str | None = None,
    end_time: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """체결/취소 완료 주문 목록 조회.

    Args:
        market: 마켓코드 필터 (옵션), None이면 전체 조회
        limit: 반환할 건수 (Upbit page size, 최대 1000)
        states: 조회 상태 목록. 기본값은 ["done", "cancel"]
        order_by: 정렬 방향 ("asc" 또는 "desc")
        start_time: 시작 시간 (ISO8601 string or datetime)
        end_time: 종료 시간 (ISO8601 string or datetime)

    Returns:
        체결/취소 주문 목록 (list of dict)
    """
    url = f"{_client.UPBIT_REST}/orders/closed"
    capped_limit = max(1, min(int(limit), 1000))
    normalized_states = states or ["done", "cancel"]
    params: dict[str, Any] = {
        "states[]": normalized_states,
        "limit": capped_limit,
        "order_by": order_by,
    }
    if market:
        params["market"] = market
    if start_time is not None:
        params["start_time"] = _format_upbit_time(start_time)
    if end_time is not None:
        params["end_time"] = _format_upbit_time(end_time)

    return await _client._request_with_auth("GET", url, query_params=params)


async def fetch_order_detail(order_uuid: str) -> dict[str, Any]:
    """단건 주문 상세 조회.

    Args:
        order_uuid: 주문 고유 ID

    Returns:
        주문 상세 정보
    """
    url = f"{_client.UPBIT_REST}/order"
    params = {"uuid": order_uuid}

    return await _client._request_with_auth("GET", url, query_params=params)


async def fetch_order_by_identifier(identifier: str) -> dict[str, Any]:
    """클라이언트 식별자로 단건 주문을 조회합니다."""
    candidate = str(identifier or "").strip()
    if not candidate:
        raise ValueError("identifier is required")
    return await _client._request_with_auth(
        "GET",
        f"{_client.UPBIT_REST}/order",
        query_params={"identifier": candidate},
    )


def adjust_price_to_upbit_unit(price: float) -> float:
    """업비트 가격 단위에 맞게 가격을 조정합니다.

    업비트 가격 단위 규칙:
    - 2,000,000원 이상: 1,000원 단위
    - 1,000,000원 이상 ~ 2,000,000원 미만: 500원 단위
    - 500,000원 이상 ~ 1,000,000원 미만: 100원 단위
    - 100,000원 이상 ~ 500,000원 미만: 50원 단위
    - 10,000원 이상 ~ 100,000원 미만: 10원 단위
    - 1,000원 이상 ~ 10,000원 미만: 5원 단위
    - 100원 이상 ~ 1,000원 미만: 1원 단위
    - 10원 이상 ~ 100원 미만: 0.1원 단위
    - 1원 이상 ~ 10원 미만: 0.01원 단위
    - 0.1원 이상 ~ 1원 미만: 0.001원 단위
    - 0.01원 이상 ~ 0.1원 미만: 0.0001원 단위
    - 0.01원 미만: 0.00001원 단위
    """
    if price >= 2_000_000:
        return round(price / 1000) * 1000
    elif price >= 1_000_000:
        return round(price / 500) * 500
    elif price >= 500_000:
        return round(price / 100) * 100
    elif price >= 100_000:
        return round(price / 50) * 50
    elif price >= 10_000:
        return round(price / 10) * 10
    elif price >= 1000:
        return round(price / 5) * 5
    elif price >= 100:
        return round(price)
    elif price >= 10:
        return round(price, 1)
    elif price >= 1:
        return round(price, 2)
    elif price >= 0.1:
        return round(price, 3)
    elif price >= 0.01:
        return round(price, 4)
    else:
        return round(price, 5)


async def cancel_and_reorder(
    order_uuid: str,
    new_price: float,
    new_quantity: float | None = None,
) -> dict[str, Any]:
    """주문 취소 후 재주문 (지정가 대기주문만 지원).

    Args:
        order_uuid: 취소 후 재주문할 주문 UUID
        new_price: 새 주문가격
        new_quantity: 새 주문수량 (None이면 잔량 유지)

    Returns:
        ``{"original_order": ..., "cancel_result": ..., "new_order": ...}``
    """
    # 1. 원주문 조회
    original_order = await fetch_order_detail(order_uuid)

    # 2. 지원 조건 확인
    if original_order.get("state") != "wait":
        return {
            "original_order": original_order,
            "cancel_result": {
                "success": False,
                "error": "Only wait-state orders can be modified",
            },
            "new_order": None,
        }

    if original_order.get("ord_type") != "limit":
        return {
            "original_order": original_order,
            "cancel_result": {
                "success": False,
                "error": "Only limit orders can be modified",
            },
            "new_order": None,
        }

    # 3. 새 수량 결정 및 유효성 검사
    if new_quantity is None:
        new_quantity = float(original_order.get("remaining_volume", 0))

    # 수량 유효성 검사: 0 이하면 즉시 실패
    if new_quantity <= 0:
        return {
            "original_order": original_order,
            "cancel_result": {
                "success": False,
                "error": "Invalid new quantity: must be positive",
            },
            "new_order": None,
        }

    # 4. 가격 보정 (업비트 단위에 맞춰)
    side = original_order.get("side")
    market = original_order.get("market")
    if not isinstance(market, str) or not market:
        return {
            "original_order": original_order,
            "cancel_result": {
                "success": False,
                "error": "Original order is missing market",
            },
            "new_order": None,
        }
    adjusted_price = adjust_price_to_upbit_unit(new_price)

    if side not in {"bid", "ask"}:
        return {
            "original_order": original_order,
            "cancel_result": {
                "success": False,
                "error": "Original order has invalid side",
            },
            "new_order": None,
        }

    # G4: a protected Upbit ask keeps one dedicated PostgreSQL advisory lock
    # from the pre-cancel check through the cancellation and replacement broker
    # responses.  The policy lookup itself occurs for every live sell (Q15),
    # while the two extra account reads happen only for an active declaration.
    protection_lease: Any | None = None
    response: dict[str, Any] | None = None
    if side == "ask":
        try:
            protection_lease = await prepare_live_sell_lease(
                account_scope="upbit_live",
                market="crypto",
                symbol=market,
            )
        except ProtectionStateUnavailable:
            return _protection_hold_result(
                original_order=original_order,
                cancel_result={
                    "success": False,
                    "error": "Protected position state is unavailable; cancel not sent.",
                    "error_code": "protection_state_unavailable",
                },
                block=None,
                phase="pre_cancel",
            )

    try:
        if protection_lease is not None and protection_lease.active:
            # The first detail was fetched before waiting for the asset lock.
            # A fill during that wait reduces the cancellation allowance, so
            # obtain the actual remaining quantity under the lock immediately
            # before the pre-cancel decision.
            try:
                refreshed_order = await fetch_order_detail(order_uuid)
            except Exception:  # noqa: BLE001 - no safe remaining-order evidence
                return _protection_hold_result(
                    original_order=original_order,
                    cancel_result={
                        "success": False,
                        "error": "Fresh order remainder unavailable; cancel not sent.",
                        "error_code": "protection_state_unavailable",
                    },
                    block=None,
                    phase="pre_cancel",
                )
            if (
                refreshed_order.get("state") != "wait"
                or refreshed_order.get("ord_type") != "limit"
                or refreshed_order.get("side") != side
                or refreshed_order.get("market") != market
            ):
                return _protection_hold_result(
                    original_order=refreshed_order,
                    cancel_result={
                        "success": False,
                        "error": "Original order changed before cancel; cancel not sent.",
                        "error_code": "protection_state_unavailable",
                    },
                    block=None,
                    phase="pre_cancel",
                )
            original_order = refreshed_order
            (
                fresh_sellable,
                fresh_held,
                sellable_observed,
            ) = await _fresh_upbit_sell_position(market)
            decision = await protection_lease.evaluate(
                quantity=new_quantity,
                kind="cancel_replace",
                fresh_broker_sellable=fresh_sellable,
                fresh_broker_held=fresh_held,
                sellable_observed=sellable_observed,
                amend_remaining_fresh=original_order.get("remaining_volume"),
            )
            if not decision.allowed:
                return _protection_hold_result(
                    original_order=original_order,
                    cancel_result={
                        "success": False,
                        "error": "Protected quantity floor blocks cancellation and reorder.",
                    },
                    block=decision.block,
                    phase="pre_cancel",
                )

        # 5. 취소 후 재주문
        cancel_result = await cancel_orders([order_uuid])
        if not cancel_result or "error" in cancel_result[0]:
            response = {
                "original_order": original_order,
                "cancel_result": cancel_result[0]
                if cancel_result
                else {"success": False, "error": "cancel failed"},
                "new_order": None,
            }
            return response

        # G4's mandatory second check: cancellation can expose the former
        # reservation while a fill races in.  Re-read H/S inside the same lease
        # and with no remaining-order allowance before the replacement POST.
        if protection_lease is not None and protection_lease.active:
            try:
                (
                    fresh_sellable,
                    fresh_held,
                    sellable_observed,
                ) = await _fresh_upbit_sell_position(market)
                decision = await protection_lease.evaluate(
                    quantity=new_quantity,
                    kind="new",
                    fresh_broker_sellable=fresh_sellable,
                    fresh_broker_held=fresh_held,
                    sellable_observed=sellable_observed,
                )
            except Exception:  # noqa: BLE001 - cancellation has already succeeded
                response = _protection_hold_result(
                    original_order=original_order,
                    cancel_result=cancel_result[0],
                    block=None,
                    phase="post_cancel",
                    error_code="protection_state_unavailable",
                    message=(
                        "Protected position state is unavailable; "
                        "replacement withheld after cancellation."
                    ),
                )
                return response
            if not decision.allowed:
                response = _protection_hold_result(
                    original_order=original_order,
                    cancel_result=cancel_result[0],
                    block=decision.block,
                    phase="post_cancel",
                )
                return response

        volume_str = f"{new_quantity:.8f}" if new_quantity else ""
        price_str = f"{adjusted_price:.5f}".rstrip("0").rstrip(".") if new_price else ""
        try:
            if side == "bid":
                new_order = await place_buy_order(
                    market, price_str, volume_str, "limit"
                )
            else:
                new_order = await place_sell_order(market, volume_str, price_str)
            response = {
                "original_order": original_order,
                "cancel_result": cancel_result[0],
                "new_order": new_order,
            }
            return response
        except Exception as exc:
            response = {
                "original_order": original_order,
                "cancel_result": cancel_result[0],
                "new_order": {"error": str(exc)},
            }
            return response
    finally:
        if protection_lease is not None:
            release_warning = await release_live_sell_lease_preserving_outcome(
                protection_lease,
                operation="upbit_cancel_reorder",
                broker_response_observed=response is not None,
            )
            cancelled = response.get("cancel_result") if response is not None else None
            if (
                release_warning is not None
                and isinstance(cancelled, dict)
                and "error" not in cancelled
            ):
                warnings = list(response.get("warnings") or [])
                if release_warning not in warnings:
                    warnings.append(release_warning)
                response["warnings"] = warnings


async def fetch_all_open_orders() -> list[dict[str, Any]]:
    """Read every ordinary and reserved open order or reject the collection."""
    size = 100
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, 51):
        batch = await _client._request_with_auth(
            "GET",
            f"{_client.UPBIT_REST}/orders/open",
            query_params={
                "states[]": ["wait", "watch"],
                "limit": size,
                "page": page,
                "order_by": "asc",
            },
        )
        if not isinstance(batch, list) or len(batch) > size:
            raise ValueError("Invalid open-order page")
        for row in batch:
            ident = row.get("uuid") if isinstance(row, dict) else None
            if not isinstance(ident, str) or not ident or ident in seen:
                raise ValueError("Open-order pagination changed during read")
            rows.append(row)
            seen.add(ident)
        if len(batch) < size:
            return rows
    raise ValueError("Open-order pagination incomplete")

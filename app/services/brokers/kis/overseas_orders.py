# pyright: reportAttributeAccessIssue=false, reportImplicitStringConcatenation=false, reportMissingTypeArgument=false
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.core.symbol import to_kis_symbol

from . import constants
from .account_no import resolve_kis_account_parts
from .order_throttle import (
    MAX_THROTTLE_RESUBMITS,
    is_provider_throttle_reject,
    throttle_backoff_seconds,
)
from .pending_pagination import pending_page
from .pre_send import PreSendHook
from .send_outcome import (
    OrderSendDisposition,
    OrderSendOutcomeTracker,
    emit_throttle_protocol_evidence,
)

if TYPE_CHECKING:
    from .protocols import KISClientProtocol


_VALID_KIS_EXCHANGE_CODES = {
    "NASD",
    "NYSE",
    "AMEX",
    "SEHK",
    "SHAA",
    "SZAA",
    "TKSE",
    "HASE",
    "VNSE",
}

_EXCHANGE_ALIAS_MAP = {
    "NASDAQ": "NASD",
    "NASDAQ_GS": "NASD",
    "NYQ": "NYSE",
    "NYSEMKT": "AMEX",
}

# ROB-733: token-expiry (EGW00123/EGW00121) 재전송 캡. 이 값을 넘으면 재-POST 대신
# fail-closed(RuntimeError). "정확히 1회 재전송"이 응답이 아니라 코드로 강제되도록
# 세 mutation 경로(order/cancel/modify)가 공유한다. 무한 재-POST → 실 자금 다중
# 제출 리스크를 차단한다.
_MAX_TOKEN_REFRESH_RESUBMITS = 1


def _is_token_expiry(js: dict[str, Any]) -> bool:
    return js.get("msg_cd") in ["EGW00123", "EGW00121"]


def _overseas_order_key(order: dict[str, Any]) -> str | None:
    """Identity key for a daily-order row (ROB-903 dedupe-aware early stop).

    KIS may re-emit the same execution row across continuation pages; the order
    number (odno) uniquely identifies a row. Returns ``None`` when no order
    number is present so callers fall back to exhaustive pagination.
    """
    odno = order.get("odno") or order.get("ODNO")
    key = str(odno).strip() if odno is not None else ""
    return key or None


def _normalize_kis_exchange_code(code: str) -> str:
    """Normalize exchange code to KIS format.

    Maps common aliases (NASDAQ -> NASD, NYQ -> NYSE, etc.) to canonical
    KIS exchange codes and validates against supported exchanges.

    Args:
        code: Exchange code to normalize (e.g., "NASDAQ", "NYSE", "NASD")

    Returns:
        Normalized KIS exchange code (e.g., "NASD", "NYSE", "AMEX")

    Raises:
        ValueError: If the exchange code is not supported
    """
    upper = str(code or "").strip().upper()
    normalized = _EXCHANGE_ALIAS_MAP.get(upper, upper)
    if normalized not in _VALID_KIS_EXCHANGE_CODES:
        raise ValueError(f"Unsupported KIS exchange_code: {code!r}")
    return normalized


class KISOverseasHistoryIncompleteError(RuntimeError):
    """The overseas daily-order history could not be read completely.

    Raised (hk 8026) only when continuation-page SYDB0050 outlasted every full
    inquiry restart. The message is unchanged from the previous plain
    ``RuntimeError``; the subclass lets a caller narrow the window and retry
    without parsing text. ``reason`` is a closed code.
    """

    reason = "continuation_sydb0050_restarts_exhausted"

    def __init__(
        self, message: str = "", *, first_page_rows: list[dict] | None = None
    ) -> None:
        super().__init__(message)
        # hk 8059: page-one rows of the last restart. They are evidence of what
        # exists in the partition (e.g. which symbols), never proof that the
        # partition is complete.
        self.first_page_rows: list[dict] = list(first_page_rows or [])


class KISOverseasHistoryUnprovableError(RuntimeError):
    """Completeness of the overseas history could not be proven (hk 8026).

    Raised by the narrowing strategy when a partition of the window still fails
    with ``KISOverseasHistoryIncompleteError``, or when the window is too wide
    to partition. ``reason`` is a closed code; no partial rows are returned.
    """

    def __init__(self, reason: str, detail: str):
        self.reason = reason
        super().__init__(
            f"KIS overseas daily order history unprovable: reason={reason} {detail}"
        )


class OverseasOrderClient:
    """Client for KIS overseas stock order operations.

    Handles buy/sell orders, cancellations, modifications, and order history
    for international markets (US, Hong Kong, Japan, etc.).
    """

    def __init__(self, parent: KISClientProtocol) -> None:
        self._parent = parent

    @property
    def _settings(self) -> Any:
        return self._parent._settings

    async def order_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        order_type: str,  # "buy" or "sell"
        quantity: int,
        price: float = 0.0,  # 0이면 시장가
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
        _token_retry_depth: int = 0,
        _throttle_retry_depth: int = 0,
    ) -> dict:
        """
        해외주식 주문 (매수/매도)

        Args:
            symbol: 종목 심볼
            exchange_code: 거래소 코드 (NASD/NYSE/AMEX 등)
            order_type: "buy"(매수) 또는 "sell"(매도)
            quantity: 주문수량
            price: 주문가격 (0이면 시장가)
            is_mock: True면 모의투자, False면 실전투자

        Returns:
            주문 결과 딕셔너리
            - odno: 주문번호
            - ord_tmd: 주문시각
        """
        await self._parent._ensure_token()

        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)
        exchange_code_normalized = _EXCHANGE_ALIAS_MAP.get(
            str(exchange_code or "").strip().upper(),
            str(exchange_code or "").strip().upper(),
        )

        if order_type.lower() == "buy":
            tr_id = (
                constants.OVERSEAS_ORDER_BUY_TR_MOCK
                if is_mock
                else constants.OVERSEAS_ORDER_BUY_TR
            )
            order_type_korean = "매수"
        elif order_type.lower() == "sell":
            if (
                is_mock
                and exchange_code_normalized in constants.OVERSEAS_US_EXCHANGE_CODES
            ):
                tr_id = constants.OVERSEAS_ORDER_SELL_TR_MOCK_US
            else:
                tr_id = (
                    constants.OVERSEAS_ORDER_SELL_TR_MOCK
                    if is_mock
                    else constants.OVERSEAS_ORDER_SELL_TR
                )
            order_type_korean = "매도"
        else:
            raise ValueError(
                f"order_type은 'buy' 또는 'sell'이어야 합니다: {order_type}"
            )

        hdr = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }

        ord_dvsn = "01" if price == 0 else "00"  # 00: 지정가, 01: 시장가

        # SLL_TYPE: 매도 주문 시 "00", 매수 주문 시 "" (공란)
        sll_type = "00" if order_type.lower() == "sell" else ""

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "OVRS_EXCG_CD": exchange_code,
            "PDNO": to_kis_symbol(symbol),
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": str(price) if price > 0 else "0",
            "CTAC_TLNO": "",
            "MGCO_APTM_ODNO": "",
            "SLL_TYPE": sll_type,
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": ord_dvsn,
        }

        logging.info(
            f"해외주식 {order_type_korean} 주문 - symbol: {symbol}, "
            f"거래소: {exchange_code}, 수량: {quantity}, 가격: {price if price > 0 else '시장가'}"
        )
        logging.debug("해외주식 주문 payload 필드: %s", sorted(body.keys()))
        logging.debug(
            "해외주식 주문 payload 핵심값 - symbol=%s, exchange=%s, order_type=%s, "
            "ord_dvsn=%s, ord_qty=%s, ovrs_ord_unpr=%s",
            symbol,
            exchange_code,
            order_type.lower(),
            body.get("ORD_DVSN"),
            body.get("ORD_QTY"),
            body.get("OVRS_ORD_UNPR"),
        )

        # ROB-BAC: see order_korea_stock — always observe the send outcome so a
        # gateway throttle rejection can be told apart from an ambiguous one.
        outcome = (
            send_outcome if send_outcome is not None else OrderSendOutcomeTracker()
        )

        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.OVERSEAS_ORDER_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="order_overseas_stock",
            tr_id=tr_id,
            # ROB-645: never re-POST an order (see domestic order_korea_stock).
            retry_request_errors=False,
            max_retries_override=0,
            # ROB-843 P1: mock-only freshness re-check at the HTTP send boundary.
            pre_send_hook=pre_send_hook,
            send_outcome=outcome,
        )

        if js.get("rt_cd") != "0":
            outcome.mark_provider_rejected()
            if js.get("msg_cd") in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    # ROB-733: 캡 초과 → 재-POST 대신 fail-closed. 실 자금 다중 제출 차단.
                    error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                    logging.error(
                        "해외주식 주문 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s "
                        "(symbol=%s, exchange=%s, order_type=%s)",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                        symbol,
                        exchange_code,
                        order_type,
                    )
                    raise RuntimeError(error_msg)
                logging.warning(
                    "해외주식 주문 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(symbol=%s, exchange=%s, order_type=%s)",
                    js.get("msg_cd"),
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    symbol,
                    exchange_code,
                    order_type,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                return await self.order_overseas_stock(
                    symbol,
                    exchange_code,
                    order_type,
                    quantity,
                    price,
                    is_mock,
                    pre_send_hook=pre_send_hook,
                    send_outcome=send_outcome,
                    _token_retry_depth=_token_retry_depth + 1,
                    _throttle_retry_depth=_throttle_retry_depth,
                )

            # ROB-BAC: bounded re-POST on a gateway per-second throttle. The
            # rejection is issued before the order engine, so the <500 response
            # with rt_cd != "0" and no ODNO proves no order was created — the
            # one rt_cd != "0" family for which ROB-645's "never re-POST" does
            # not apply. Ambiguous outcomes (5xx-with-body, timeouts) still
            # fail closed via the NOT_CREATED check.
            if is_provider_throttle_reject(js.get("msg_cd"), js.get("msg1")):
                emit_throttle_protocol_evidence(
                    order_surface="overseas",
                    provider_message_code=js.get("msg_cd"),
                    outcome=outcome,
                )
                if outcome.disposition is not OrderSendDisposition.NOT_CREATED:
                    logging.error(
                        "해외주식 주문 초당한도 거절이나 결과 불확정(http=%s) - "
                        "fail-closed (symbol=%s, exchange=%s, order_type=%s)",
                        outcome.last_http_status,
                        symbol,
                        exchange_code,
                        order_type,
                    )
                elif _throttle_retry_depth < MAX_THROTTLE_RESUBMITS:
                    delay = throttle_backoff_seconds(_throttle_retry_depth)
                    logging.warning(
                        "해외주식 주문 초당 거래건수 초과(%s) - %.2fs 후 재전송(%d/%d) "
                        "(symbol=%s, exchange=%s, order_type=%s)",
                        js.get("msg_cd"),
                        delay,
                        _throttle_retry_depth + 1,
                        MAX_THROTTLE_RESUBMITS,
                        symbol,
                        exchange_code,
                        order_type,
                    )
                    await asyncio.sleep(delay)
                    return await self.order_overseas_stock(
                        symbol,
                        exchange_code,
                        order_type,
                        quantity,
                        price,
                        is_mock,
                        pre_send_hook=pre_send_hook,
                        send_outcome=send_outcome,
                        _token_retry_depth=_token_retry_depth,
                        _throttle_retry_depth=_throttle_retry_depth + 1,
                    )
                else:
                    logging.error(
                        "해외주식 주문 초당한도 재전송 캡(%d) 초과 - fail-closed "
                        "(symbol=%s, exchange=%s, order_type=%s)",
                        MAX_THROTTLE_RESUBMITS,
                        symbol,
                        exchange_code,
                        order_type,
                    )

            error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
            logging.error(f"해외주식 주문 실패: {error_msg}")
            raise RuntimeError(error_msg)

        output = js.get("output", {})

        result = {
            "odno": output.get("ODNO"),  # 주문번호
            "ord_tmd": output.get("ORD_TMD"),  # 주문시각
            "msg": js.get("msg1"),  # 응답메시지
            # ROB-843: preserve the provider-verified accepted contract (reached
            # only when rt_cd == "0") for the kis_mock result boundary.
            "rt_cd": js.get("rt_cd"),
            "msg_cd": js.get("msg_cd"),
        }

        logging.info(
            f"{order_type_korean} 주문 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )

        return result

    async def buy_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        quantity: int,
        price: float = 0.0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict:
        """해외주식 매수 주문 편의 메서드."""
        return await self.order_overseas_stock(
            symbol,
            exchange_code,
            "buy",
            quantity,
            price,
            is_mock,
            pre_send_hook=pre_send_hook,
        )

    async def sell_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        quantity: int,
        price: float = 0.0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict:
        """해외주식 매도 주문 편의 메서드."""
        return await self.order_overseas_stock(
            symbol,
            exchange_code,
            "sell",
            quantity,
            price,
            is_mock,
            pre_send_hook=pre_send_hook,
        )

    async def inquire_overseas_orders(
        self,
        exchange_code: str = "NASD",
        is_mock: bool = False,
        *,
        require_complete: bool = False,
    ) -> list[dict]:
        """
        해외주식 미체결 주문 조회 (모든 페이지 조회)

        Args:
            exchange_code: 거래소 코드 (NASD/NYSE/AMEX 등)
            is_mock: True면 모의투자, False면 실전투자

        Returns:
            미체결 주문 목록 (list of dict)
            각 항목:
            - odno: 주문번호
            - orgn_odno: 원주문번호
            - sll_buy_dvsn_cd: 매도매수구분코드 (01:매도, 02:매수)
            - sll_buy_dvsn_cd_name: 매도매수구분명
            - rvse_cncl_dvsn: 정정취소구분
            - rvse_cncl_dvsn_name: 정정취소구분명
            - pdno: 상품번호(종목코드)
            - prdt_name: 상품명
            - ft_ord_qty: 주문수량
            - ft_ord_unpr3: 주문단가
            - ft_ccld_qty: 체결수량
            - nccs_qty: 미체결수량
            - ft_ccld_unpr3: 체결단가
            - ft_ccld_amt3: 체결금액
            - prcs_stat_name: 처리상태명
            - rjct_rson: 거부사유
            - ord_dt: 주문일자
            - ord_tmd: 주문시각
        """
        if is_mock:
            raise RuntimeError(
                "KIS overseas pending-orders inquiry (TTTS3018R) is not "
                "available in mock mode."
            )

        await self._parent._ensure_token()

        # 계좌번호 확인
        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        # 미체결 조회는 실전/모의 구분 없이 동일한 TR_ID 사용
        tr_id = constants.OVERSEAS_ORDER_INQUIRY_TR

        all_orders = []
        seen_cursors: set[tuple[str, str]] = set()
        ctx_area_fk200 = ""
        ctx_area_nk200 = ""
        tr_cont = ""  # 연속조회 구분: 최초 조회 시 공백, 연속 조회 시 "N"
        page = 1
        max_pages = 10  # 최대 페이지 수 제한
        token_refresh_resubmits = 0

        logging.info(f"해외주식 미체결 주문 조회 시작 - exchange: {exchange_code}")

        while page <= max_pages:
            hdr = self._parent._hdr_base | {
                "authorization": f"Bearer {self._settings.kis_access_token}",
                "tr_id": tr_id,
                "tr_cont": tr_cont,  # 연속조회 여부 (첫 조회: "", 이후: "N")
            }

            params = {
                "CANO": cano,
                "ACNT_PRDT_CD": acnt_prdt_cd,
                "OVRS_EXCG_CD": exchange_code,  # 해외거래소코드 (NASD는 미국 전체 조회)
                "SORT_SQN": "DS",  # 정렬순서 (DS:정순, AS:역순)
                "CTX_AREA_FK200": ctx_area_fk200,  # 연속조회검색조건200
                "CTX_AREA_NK200": ctx_area_nk200,  # 연속조회키200
            }

            logging.info(
                f"페이지 {page} 조회 (tr_cont: '{tr_cont}', NK200: '{ctx_area_nk200[:20] if ctx_area_nk200 else 'empty'}...')"
            )

            request = (
                self._parent._request_with_rate_limit_with_headers
                if require_complete
                else self._parent._request_with_rate_limit
            )
            response = await request(
                "GET",
                self._parent._kis_url(constants.OVERSEAS_ORDER_INQUIRY_URL),
                headers=hdr,
                params=params,
                timeout=10,
                api_name="inquire_overseas_orders",
                tr_id=tr_id,
            )

            js, response_headers = (
                response if isinstance(response, tuple) else (response, {})
            )
            if js.get("rt_cd") != "0":
                if _is_token_expiry(js):
                    if token_refresh_resubmits >= _MAX_TOKEN_REFRESH_RESUBMITS:
                        error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                        logging.error(f"미체결 주문 조회 실패: {error_msg}")
                        raise RuntimeError(error_msg)
                    token_refresh_resubmits += 1
                    await self._parent._token_manager.clear_token(
                        hdr["authorization"].removeprefix("Bearer ")
                    )
                    await self._parent._ensure_token()
                    continue

                error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                logging.error(f"미체결 주문 조회 실패: {error_msg}")
                raise RuntimeError(error_msg)

            if require_complete:
                orders, cursor = pending_page(
                    js,
                    response_headers,
                    "200",
                    seen_cursors,
                    page_limit_reached=page == max_pages,
                )
                all_orders.extend(orders)
                if cursor is None:
                    break
                ctx_area_fk200, ctx_area_nk200 = cursor
                tr_cont = "N"
                page += 1
                await asyncio.sleep(0.1)
                continue

            orders = js.get("output", [])
            if not orders:
                logging.info(f"페이지 {page}에서 더 이상 주문이 없음")
                break

            all_orders.extend(orders)
            logging.info(
                f"페이지 {page}: {len(orders)}건 조회 (누적: {len(all_orders)}건)"
            )

            # 다음 페이지 키 확인
            new_ctx_area_fk200 = js.get("ctx_area_fk200", "")
            new_ctx_area_nk200 = js.get("ctx_area_nk200", "")

            logging.info(
                f"  반환된 FK200: '{new_ctx_area_fk200[:20] if new_ctx_area_fk200 else 'empty'}...'"
            )
            logging.info(
                f"  반환된 NK200: '{new_ctx_area_nk200[:20] if new_ctx_area_nk200 else 'empty'}...'"
            )

            # 연속조회 키가 없거나 이전과 동일하면 마지막 페이지
            if not new_ctx_area_nk200 or new_ctx_area_nk200 == ctx_area_nk200:
                logging.info("마지막 페이지 도달 (연속조회 키 없음 또는 동일)")
                break

            # 다음 페이지를 위한 설정
            ctx_area_fk200 = new_ctx_area_fk200
            ctx_area_nk200 = new_ctx_area_nk200
            tr_cont = "N"  # 두 번째 페이지부터는 "N" 설정

            page += 1
            await asyncio.sleep(0.1)  # API 호출 제한 방지

        logging.info(f"미체결 주문 조회 완료: 총 {len(all_orders)}건")

        return all_orders

    async def cancel_overseas_order(
        self,
        order_number: str,
        symbol: str,
        exchange_code: str,
        quantity: int,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
        _token_retry_depth: int = 0,
    ) -> dict:
        """
        해외주식 주문 취소

        Args:
            order_number: 취소할 원주문번호
            symbol: 종목 심볼
            exchange_code: 거래소 코드
            quantity: 주문 수량
            is_mock: True면 모의투자, False면 실전투자

        Returns:
            취소 결과 딕셔너리
            - odno: 주문번호
            - ord_tmd: 주문시각
            - msg: 응답메시지
        """
        await self._parent._ensure_token()

        # 계좌번호 확인
        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        # Normalize exchange code to KIS format
        normalized_exchange_code = _normalize_kis_exchange_code(exchange_code)

        tr_id = (
            constants.OVERSEAS_ORDER_CANCEL_TR_MOCK
            if is_mock
            else constants.OVERSEAS_ORDER_CANCEL_TR
        )

        hdr = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "OVRS_EXCG_CD": normalized_exchange_code,  # 해외거래소코드
            "PDNO": to_kis_symbol(symbol),  # 상품번호(종목코드) (DB형식 . -> KIS형식 /)
            "ORGN_ODNO": order_number,  # 원주문번호
            "RVSE_CNCL_DVSN_CD": "02",  # 정정취소구분코드 (01:정정, 02:취소)
            "ORD_QTY": str(quantity),  # 주문수량
            "OVRS_ORD_UNPR": "0",  # 해외주문단가 (취소 시 0)
            "MGCO_APTM_ODNO": "",  # 운용사지정주문번호
            "ORD_SVR_DVSN_CD": "0",  # 주문서버구분코드
        }

        logging.info(
            f"해외주식 주문 취소 - symbol: {symbol}, "
            f"주문번호: {order_number}, 거래소: {normalized_exchange_code}"
        )

        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.OVERSEAS_ORDER_CANCEL_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="cancel_overseas_order",
            tr_id=tr_id,
            # ROB-645: keep the no-double-submit policy uniform across mutations.
            retry_request_errors=False,
            max_retries_override=0,
            pre_send_hook=pre_send_hook,
        )

        if js.get("rt_cd") != "0":
            if js.get("msg_cd") in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    # ROB-733: 캡 초과 → 재-POST 대신 fail-closed.
                    error_msg = (
                        f"KIS cancel order failed: {js.get('msg_cd')} "
                        f"{js.get('msg1')} (order_id={order_number}, "
                        f"symbol={symbol}, exchange={normalized_exchange_code})"
                    )
                    logging.error(
                        "해외주식 취소 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                    )
                    raise RuntimeError(error_msg)
                logging.warning(
                    "해외주식 취소 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(order_id=%s, symbol=%s, exchange=%s)",
                    js.get("msg_cd"),
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    order_number,
                    symbol,
                    normalized_exchange_code,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                return await self.cancel_overseas_order(
                    order_number,
                    symbol,
                    exchange_code,
                    quantity,
                    is_mock,
                    pre_send_hook=pre_send_hook,
                    _token_retry_depth=_token_retry_depth + 1,
                )

            error_msg = (
                f"KIS cancel order failed: {js.get('msg_cd')} {js.get('msg1')} "
                f"(order_id={order_number}, symbol={symbol}, "
                f"exchange={normalized_exchange_code})"
            )
            logging.error(f"주문 취소 실패: {error_msg}")
            raise RuntimeError(error_msg)

        output = js.get("output", {})

        result = {
            "odno": output.get("ODNO"),  # 주문번호
            "ord_tmd": output.get("ORD_TMD"),  # 주문시각
            "msg": js.get("msg1"),  # 응답메시지
        }

        logging.info(
            f"주문 취소 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )

        return result

    async def inquire_daily_order_overseas(
        self,
        start_date: str,
        end_date: str,
        symbol: str = "%",
        exchange_code: str = "NASD",
        side: str = "00",
        order_number: str = "",
        is_mock: bool = False,
        max_pages: int = 100,
        inter_page_delay: float = 0.1,
        stop_when_no_new_rows: bool = False,
        *,
        allow_partial_on_transient_exhausted: bool = False,
        first_page_terminal_match: Callable[[list[dict]], dict | None] | None = None,
    ) -> list[dict]:
        """
        해외주식 일별 체결조회 (주문 히스토리)

        Args:
            start_date: 조회 시작일자 (YYYYMMDD)
            end_date: 조회 종료일자 (YYYYMMDD)
            symbol: 종목 심볼 (%: 전체 조회 시 필터링)
            exchange_code: 거래소 코드 (NASD/NYSE/AMEX 등)
            side: 매도매수구분 (00:전체, 01:매도, 02:매수)
            order_number: 주문번호 (해외주식은 미지원으로 무시됨)
            is_mock: True면 모의투자, False면 실전투자
            max_pages: 최대 조회 페이지 수
            inter_page_delay: 연속조회 페이지 사이 sleep(초). KIS는 이미 19 req/s
                sliding-window rate limiter로 페이싱되므로 이 sleep은 이중 스로틀.
                기본 0.1(현행 유지) — 표시(display) 경로는 0.0으로 넘겨 rate limiter에만
                의존한다(ROB-903). reconcile/fill-evidence 경로는 기본값 유지.
            stop_when_no_new_rows: True면 non-empty 페이지가 새 주문행(odno 기준)을 하나도
                더하지 못하는 순간 중단한다. KIS는 연속조회 커서(nk200)가 계속 전진해도
                동일 행을 중복 반환하는 경우가 있어(runaway 100페이지) 표시 경로 비용을
                증폭시킨다. 이 시점에는 이미 모든 고유 행을 수집했으므로 증거 손실이 없다.
                기본 False(현행 exhaustive pagination 유지) — reconcile 경로는 기본값 유지.
            allow_partial_on_transient_exhausted: True면 재시도 가능한(msg_cd) 오류가
                RETRYABLE_MAX_ATTEMPTS를 소진했더라도 이미 누적된 행을 반환한다. 기본
                False — 누적 행이 있어도 RuntimeError로 실패한다(부분 목록을 완전한
                목록처럼 돌려주지 않는다). 이 키워드는 표시(display) 전용 호출자만
                넘긴다. 단 continuation SYDB0050은 전체 조회 재시작을 우선하며,
                재시작 예산 소진 시 이 옵션과 무관하게 RuntimeError로 실패한다.
                reconcile/fill-evidence·정정취소 주문 조회는 부분 목록을 증거로 쓰면
                주문 부재를 잘못 단정하므로 기본값을 유지한다.

            first_page_terminal_match: P6 single-order evidence only. On a page-two
                SYDB0050, return just the validated terminal row from page one
                when the callback can establish it. Otherwise use normal restart
                behavior. This never returns a partial order history.

        Returns:
            체결 주문 목록 (list of dict)

        Raises:
            RuntimeError: 페이지가 max_pages에 닿았거나(truncated), 재시도 가능한 오류가
                한 페이지에서 소진된 경우. 두 경우 모두 반환된 목록은 완전하지 않다.
        """
        await self._parent._ensure_token()

        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        tr_id = (
            constants.OVERSEAS_DAILY_ORDER_TR_MOCK
            if is_mock
            else constants.OVERSEAS_DAILY_ORDER_TR
        )

        all_orders = []
        seen_order_keys: set[str] = set()
        ctx_area_fk200 = ""
        ctx_area_nk200 = ""
        tr_cont = ""
        page = 1
        page_limit = max(1, int(max_pages))
        truncated = False
        transient_retry_count = 0
        token_refresh_resubmits = 0
        inquiry_restart_count = 0
        first_page_rows: list[dict] = []

        logging.info(f"해외주식 체결조회 시작 - {start_date} ~ {end_date}")

        while page <= page_limit:
            hdr = self._parent._hdr_base | {
                "authorization": f"Bearer {self._settings.kis_access_token}",
                "tr_id": tr_id,
                "tr_cont": tr_cont,
            }

            params = {
                "CANO": cano,
                "ACNT_PRDT_CD": acnt_prdt_cd,
                "PDNO": to_kis_symbol(symbol) if symbol != "%" else "",
                "ORD_STRT_DT": start_date,
                "ORD_END_DT": end_date,
                "SLL_BUY_DVSN": side,
                "CCLD_NCCS_DVSN": "00",
                "OVRS_EXCG_CD": exchange_code,
                "SORT_SQN": "DS",
                "ORD_DT": "",
                "ORD_GNO_BRNO": "",
                "ODNO": "",
                "CTX_AREA_FK200": ctx_area_fk200,
                "CTX_AREA_NK200": ctx_area_nk200,
            }

            logging.info(
                f"페이지 {page} 조회 (tr_cont: '{tr_cont}', NK200: '{ctx_area_nk200[:20] if ctx_area_nk200 else 'empty'}...')"
            )

            js = await self._parent._request_with_rate_limit(
                "GET",
                self._parent._kis_url(constants.OVERSEAS_DAILY_ORDER_URL),
                headers=hdr,
                params=params,
                timeout=10,
                api_name="inquire_daily_order_overseas",
                tr_id=tr_id,
            )

            if js.get("rt_cd") != "0":
                if _is_token_expiry(js):
                    if token_refresh_resubmits >= _MAX_TOKEN_REFRESH_RESUBMITS:
                        error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                        logging.error(f"해외주식 체결조회 실패: {error_msg}")
                        raise RuntimeError(error_msg)
                    token_refresh_resubmits += 1
                    await self._parent._token_manager.clear_token(
                        hdr["authorization"].removeprefix("Bearer ")
                    )
                    await self._parent._ensure_token()
                    continue

                if js.get("msg_cd") in constants.RETRYABLE_MSG_CODES:
                    if page > 1 and js.get("msg_cd") == "SYDB0050":
                        if page == 2 and first_page_terminal_match is not None:
                            matched = first_page_terminal_match(all_orders)
                            if matched is not None:
                                logging.info(
                                    "P6 terminal order evidence retained after continuation SYDB0050"
                                )
                                return [matched]
                        if inquiry_restart_count < constants.RETRYABLE_MAX_ATTEMPTS:
                            inquiry_restart_count += 1
                            logging.warning(
                                "해외주식 체결조회 continuation SYDB0050 — 전체 조회를 다시 시작합니다 "
                                "(재시작 %d/%d, page=%d, accumulated=%d)",
                                inquiry_restart_count,
                                constants.RETRYABLE_MAX_ATTEMPTS,
                                page,
                                len(all_orders),
                            )
                            await asyncio.sleep(
                                constants.RETRYABLE_BASE_DELAY * inquiry_restart_count
                            )
                            all_orders.clear()
                            seen_order_keys.clear()
                            ctx_area_fk200 = ""
                            ctx_area_nk200 = ""
                            tr_cont = ""
                            page = 1
                            transient_retry_count = 0
                            continue

                        incomplete_msg = (
                            "KIS overseas daily order history incomplete: full inquiry "
                            f"restarts exhausted at page={page} "
                            f"(accumulated={len(all_orders)}, "
                            f"msg_cd={js.get('msg_cd')}) for {start_date}~{end_date}"
                        )
                        logging.error(incomplete_msg)
                        raise KISOverseasHistoryIncompleteError(
                            incomplete_msg, first_page_rows=first_page_rows
                        )

                    transient_retry_count += 1
                    error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                    if transient_retry_count < constants.RETRYABLE_MAX_ATTEMPTS:
                        logging.warning(
                            "해외주식 체결조회 transient 에러 (시도 %d/%d, page=%d, accumulated=%d): %s",
                            transient_retry_count,
                            constants.RETRYABLE_MAX_ATTEMPTS,
                            page,
                            len(all_orders),
                            error_msg,
                        )
                        await asyncio.sleep(
                            constants.RETRYABLE_BASE_DELAY * transient_retry_count
                        )
                        continue

                    if all_orders and allow_partial_on_transient_exhausted:
                        logging.warning(
                            "해외주식 체결조회 연속조회 중 transient 에러가 반복되어 "
                            "누적 %d건을 반환합니다 (page=%d): %s",
                            len(all_orders),
                            page,
                            error_msg,
                        )
                        break

                    incomplete_msg = (
                        "KIS overseas daily order history incomplete: retryable "
                        f"errors exhausted at page={page} "
                        f"(accumulated={len(all_orders)}, "
                        f"msg_cd={js.get('msg_cd')}) for {start_date}~{end_date}"
                    )
                    logging.error(incomplete_msg)
                    raise RuntimeError(incomplete_msg)

                error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                logging.error(f"해외주식 체결조회 실패: {error_msg}")
                raise RuntimeError(error_msg)

            orders = js.get("output1") or js.get("output", [])

            if not orders:
                logging.info(f"페이지 {page}에서 더 이상 주문이 없음")
                break

            if page == 1:
                first_page_rows = list(orders)

            # ROB-903: on the display path, halt once a page contributes no new
            # order rows (KIS re-emits duplicate rows across continuation pages
            # with an ever-advancing cursor). Every unique row is already
            # collected, so this loses no fill evidence. Reconcile keeps the
            # default (stop_when_no_new_rows=False) → exhaustive pagination.
            if stop_when_no_new_rows:
                page_keys = {
                    key for o in orders if (key := _overseas_order_key(o)) is not None
                }
                if page_keys and page_keys <= seen_order_keys:
                    logging.info("연속조회 새 주문행 없음 — 조기 종료(display)")
                    break
                seen_order_keys |= page_keys

            all_orders.extend(orders)
            logging.info(
                f"페이지 {page}: {len(orders)}건 조회 (누적: {len(all_orders)}건)"
            )

            new_ctx_area_fk200 = js.get("ctx_area_fk200", "")
            new_ctx_area_nk200 = js.get("ctx_area_nk200", "")

            if not new_ctx_area_nk200 or new_ctx_area_nk200 == ctx_area_nk200:
                logging.info("마지막 페이지 도달 (연속조회 키 없음 또는 동일)")
                break

            ctx_area_fk200 = new_ctx_area_fk200
            ctx_area_nk200 = new_ctx_area_nk200
            tr_cont = "N"

            page += 1
            if page > page_limit:
                truncated = True
                break
            if inter_page_delay > 0:
                await asyncio.sleep(inter_page_delay)

        if truncated:
            raise RuntimeError(
                "KIS overseas daily order history truncated "
                f"at max_pages={page_limit} for {start_date}~{end_date}"
            )

        logging.info(f"해외주식 체결조회 완료: 총 {len(all_orders)}건")
        return all_orders

    async def modify_overseas_order(
        self,
        order_number: str,
        symbol: str,
        exchange_code: str,
        quantity: int,
        new_price: float,
        is_mock: bool = False,
        *,
        _token_retry_depth: int = 0,
    ) -> dict:
        """
        해외주식 주문 정정 (가격/수량 변경)

        Args:
            order_number: 정정할 원주문번호
            symbol: 종목 심볼
            exchange_code: 거래소 코드 (NASD/NYSE/AMEX 등)
            quantity: 새 주문수량
            new_price: 새 주문단가
            is_mock: True면 모의투자, False면 실전투자

        Returns:
            정정 결과 딕셔너리
            - odno: 주문번호
            - ord_tmd: 주문시각
            - msg: 응답메시지
        """
        await self._parent._ensure_token()

        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        tr_id = (
            constants.OVERSEAS_ORDER_CANCEL_TR_MOCK
            if is_mock
            else constants.OVERSEAS_ORDER_CANCEL_TR
        )

        hdr = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "OVRS_EXCG_CD": exchange_code,
            "PDNO": to_kis_symbol(symbol),
            "ORGN_ODNO": order_number,
            "RVSE_CNCL_DVSN_CD": "01",  # 정정취소구분코드 (01:정정, 02:취소)
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": str(new_price),
            "MGCO_APTM_ODNO": "",
            "ORD_SVR_DVSN_CD": "0",
        }

        logging.info(
            f"해외주식 주문 정정 - symbol: {symbol}, 거래소: {exchange_code}, 주문번호: {order_number}"
        )

        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.OVERSEAS_ORDER_CANCEL_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="modify_overseas_order",
            tr_id=tr_id,
            # ROB-645: a re-applied modify can double-mutate; do not re-POST.
            retry_request_errors=False,
            max_retries_override=0,
        )

        if js.get("rt_cd") != "0":
            if js.get("msg_cd") in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    # ROB-733: 캡 초과 → 재-POST 대신 fail-closed.
                    error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                    logging.error(
                        "해외주식 정정 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s "
                        "(order_id=%s, symbol=%s, exchange=%s)",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                        order_number,
                        symbol,
                        exchange_code,
                    )
                    raise RuntimeError(error_msg)
                logging.warning(
                    "해외주식 정정 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(order_id=%s, symbol=%s, exchange=%s)",
                    js.get("msg_cd"),
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    order_number,
                    symbol,
                    exchange_code,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                return await self.modify_overseas_order(
                    order_number,
                    symbol,
                    exchange_code,
                    quantity,
                    new_price,
                    is_mock,
                    _token_retry_depth=_token_retry_depth + 1,
                )

            error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
            logging.error(f"주문 정정 실패: {error_msg}")
            raise RuntimeError(error_msg)

        output = js.get("output", {})

        result = {
            "odno": output.get("ODNO"),
            "ord_tmd": output.get("ORD_TMD"),
            "msg": js.get("msg1"),
        }

        logging.info(
            f"주문 정정 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )
        return result

# pyright: reportAttributeAccessIssue=false, reportImplicitStringConcatenation=false, reportMissingTypeArgument=false
from __future__ import annotations

import asyncio
import inspect
import logging
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

from app.services.kis_live_p2_dispatch import (
    account_reference,
    current_pilot_dispatch,
    has_pilot_dispatch,
    pilot_send_hook,
)
from app.services.kr_symbol_universe_service import is_nxt_eligible

from . import constants
from .account_no import resolve_kis_account_parts
from .base import _log_kis_api_failure
from .live_shadow_witness import (
    LiveShadowWitness,
    report_observation_failure,
)
from .live_shadow_witness import (
    current as current_live_shadow_witness,
)
from .order_throttle import (
    MAX_THROTTLE_RESUBMITS,
    is_provider_throttle_reject,
    throttle_backoff_seconds,
)
from .pre_send import DOMESTIC_SEND_CONTEXT, PreSendHook
from .send_outcome import (
    OrderSendDisposition,
    OrderSendOutcomeTracker,
    emit_throttle_protocol_evidence,
)

if TYPE_CHECKING:
    from .protocols import KISClientProtocol


# ROB-739: token-expiry (EGW00123/EGW00121) 재전송 캡. 이 값을 넘으면 재-POST 대신
# fail-closed(RuntimeError). KR live mutation 경로(order/cancel/modify)의 무한 재-POST
# 및 실 주문 다중 제출 리스크를 차단한다.
_MAX_TOKEN_REFRESH_RESUBMITS = 1


def _domestic_send_context(
    hook: PreSendHook | None,
    *,
    cano: str,
    product: str,
    venue: str,
    quantity: str,
    price: str,
    symbol: str,
    side: str,
    original_order_no: str | None = None,
    branch_no: str | None = None,
) -> PreSendHook | None:
    if hook is None:
        return None

    async def run() -> None:
        token = DOMESTIC_SEND_CONTEXT.set(
            (
                cano,
                product,
                venue,
                quantity,
                price,
                symbol,
                side,
                original_order_no,
                branch_no,
            )
        )
        try:
            await hook()
        finally:
            DOMESTIC_SEND_CONTEXT.reset(token)

    return run


def _capture_witness_echo(
    witness: LiveShadowWitness, response: dict[str, object]
) -> None:
    """Observation only: never alter the order call or its result."""
    try:
        witness.capture_raw_echo(response)
    except Exception:
        report_observation_failure("kis_live_witness_echo_capture_failed")


async def _domestic_exchange_route(stock_code: str, *, is_mock: bool) -> str:
    """Resolve the venue at every domestic mutation boundary.

    KR-B0's KIS mock runner is KRX regular-session only.  This is deliberately
    a route decision inside the existing place/cancel/modify path rather than
    an ``is_mock`` bypass around it: mock retries execute this helper again and
    can never inherit SOR from an NXT-eligible symbol.
    """
    if is_mock:
        return "KRX"
    nxt = await is_nxt_eligible(stock_code)
    return "SOR" if nxt else "KRX"


def _guard_kis_mock_writer(
    mutation_path: str,
    *,
    operation: str = "place",
    lane_id: str = "kr.kis.mock",
):
    """Pin mock client and VTS identity on each domestic mutation attempt.

    Live calls return before the mock boundary. No coordinator grant or lease is
    used by the mock transport path.
    """

    def decorate(method):
        signature = inspect.signature(method)
        accepts_hook = "pre_send_hook" in signature.parameters

        @wraps(method)
        async def guarded(self, *args, **kwargs):
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
            if not bool(bound.arguments.get("is_mock", False)):
                return await method(self, *args, **kwargs)

            from app.services.kis_mock_runner.singleton import (
                kis_mock_mutation_authority,
            )

            caller_hook = bound.arguments.get("pre_send_hook") if accepts_hook else None
            from app.services.kis_mock_runner.singleton import KISMockOperation

            async with kis_mock_mutation_authority(
                client=self._parent,
                path=mutation_path,
                operation=KISMockOperation(operation),
                lane_id=lane_id,
                caller_pre_send_hook=caller_hook,
            ) as authority:
                if accepts_hook and authority.pre_send_hook is not None:
                    kwargs = dict(kwargs)
                    kwargs["pre_send_hook"] = authority.pre_send_hook
                return await method(self, *args, **kwargs)

        return guarded

    return decorate


def _domestic_order_key(order: dict[str, Any]) -> str | None:
    """Identity key for a daily-order row (ROB-903 dedupe-aware early stop).

    KIS re-emits the same execution row across continuation pages; the order
    number (odno) uniquely identifies a row. Returns ``None`` when absent so
    callers fall back to exhaustive pagination.
    """
    odno = order.get("odno") or order.get("ODNO")
    key = str(odno).strip() if odno is not None else ""
    return key or None


class DomesticOrderClient:
    """Client for KIS domestic (Korean) stock order operations.

    Handles buy/sell orders, cancellations, modifications, and order history.
    """

    def __init__(self, parent: KISClientProtocol) -> None:
        self._parent = parent

    @property
    def _settings(self) -> Any:
        return self._parent._settings

    @staticmethod
    def _extract_korea_order_orgno(order: dict[str, Any]) -> str | None:
        for key in (
            "KRX_FWDG_ORD_ORGNO",
            "krx_fwdg_ord_orgno",
            "ORD_GNO_BRNO",
            "ord_gno_brno",
        ):
            value = order.get(key)
            if value is None:
                continue
            orgno = str(value).strip()
            if orgno:
                return orgno
        return None

    async def _resolve_korea_order_orgno(
        self,
        order_number: str,
        stock_code: str | None,
        is_mock: bool,
    ) -> str:
        target_order_number = order_number.strip()
        target_stock_code = stock_code.strip() if stock_code is not None else None

        parent_inquire_orders = getattr(self._parent, "inquire_korea_orders", None)
        if callable(parent_inquire_orders):
            result = cast(Any, parent_inquire_orders)(is_mock=is_mock)
            if inspect.isawaitable(result):
                open_orders = await result
            else:
                open_orders = result
        else:
            open_orders = await self.inquire_korea_orders(is_mock=is_mock)

        for order in open_orders:
            listed_order_number = (
                order.get("odno")
                or order.get("ODNO")
                or order.get("ord_no")
                or order.get("ORD_NO")
            )
            if str(listed_order_number).strip() != target_order_number:
                continue

            if target_stock_code:
                listed_stock_code = order.get("pdno") or order.get("PDNO")
                if str(listed_stock_code).strip() != target_stock_code:
                    continue

            orgno = self._extract_korea_order_orgno(order)
            if orgno:
                return orgno

        raise ValueError(f"KRX_FWDG_ORD_ORGNO not found for order {order_number}")

    async def inquire_korea_orders(
        self,
        is_mock: bool = False,
    ) -> list[dict]:
        """
        국내주식 정정취소가능주문 조회 (모든 페이지 조회)

        Args:
            is_mock: True면 모의투자, False면 실전투자

        Returns:
            미체결 주문 목록 (list of dict)
            각 항목:
            - ord_no: 주문번호
            - orgn_ord_no: 원주문번호
            - sll_buy_dvsn_cd: 매도매수구분코드 (01:매도, 02:매수)
            - sll_buy_dvsn_cd_name: 매도매수구분명
            - rvse_cncl_dvsn_cd: 정정취소구분코드
            - pdno: 상품번호(종목코드)
            - prdt_name: 상품명
            - ord_qty: 주문수량
            - ord_unpr: 주문단가
            - ord_tmd: 주문시각
        """
        if is_mock:
            raise RuntimeError(
                "KIS domestic pending-orders inquiry (TTTC8036R) is not "
                "available in mock mode."
            )

        await self._parent._ensure_token()

        # 계좌번호 확인
        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        # Live-only TR. Mock account returns EGW02006 모의투자 TR 이 아닙니다 —
        # is_mock=True is rejected at the top of this function.
        tr_id = constants.DOMESTIC_ORDER_INQUIRY_TR

        all_orders = []
        ctx_area_fk100 = ""
        ctx_area_nk100 = ""
        tr_cont = ""  # 연속조회 구분: 최초 조회 시 공백, 연속 조회 시 "N"
        page = 1
        max_pages = 10  # 최대 페이지 수 제한

        logging.info("국내주식 미체결 주문 조회 시작")

        while page <= max_pages:
            hdr = self._parent._hdr_base | {
                "authorization": f"Bearer {self._settings.kis_access_token}",
                "tr_id": tr_id,
                "tr_cont": tr_cont,  # 연속조회 여부 (첫 조회: "", 이후: "N")
            }

            params = {
                "CANO": cano,
                "ACNT_PRDT_CD": acnt_prdt_cd,
                "CTX_AREA_FK100": ctx_area_fk100,  # 연속조회검색조건100
                "CTX_AREA_NK100": ctx_area_nk100,  # 연속조회키100
                "INQR_DVSN_1": "0",  # 조회구분1 (0:조회순서, 1:주문순, 2:종목순)
                "INQR_DVSN_2": "0",  # 조회구분2 (0:전체, 1:매도, 2:매수)
            }

            logging.info(
                f"페이지 {page} 조회 (tr_cont: '{tr_cont}', NK100: '{ctx_area_nk100[:20] if ctx_area_nk100 else 'empty'}...')"
            )

            js = await self._parent._request_with_rate_limit(
                "GET",
                self._parent._kis_url(constants.DOMESTIC_ORDER_INQUIRY_URL),
                headers=hdr,
                params=params,
                timeout=10,
                api_name="inquire_korea_orders",
                tr_id=tr_id,
            )

            if js.get("rt_cd") != "0":
                if js.get("msg_cd") in ["EGW00123", "EGW00121"]:
                    await self._parent._token_manager.clear_token(
                        hdr["authorization"].removeprefix("Bearer ")
                    )
                    await self._parent._ensure_token()
                    continue

                error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                logging.error(f"미체결 주문 조회 실패: {error_msg}")
                raise RuntimeError(error_msg)

            # output: 미체결 주문 목록
            orders = js.get("output", [])

            if not orders:
                logging.info(f"페이지 {page}에서 더 이상 주문이 없음")
                break

            all_orders.extend(orders)
            logging.info(
                f"페이지 {page}: {len(orders)}건 조회 (누적: {len(all_orders)}건)"
            )

            # 다음 페이지 키 확인
            new_ctx_area_fk100 = js.get("ctx_area_fk100", "")
            new_ctx_area_nk100 = js.get("ctx_area_nk100", "")

            logging.info(
                f"  반환된 FK100: '{new_ctx_area_fk100[:20] if new_ctx_area_fk100 else 'empty'}...'"
            )
            logging.info(
                f"  반환된 NK100: '{new_ctx_area_nk100[:20] if new_ctx_area_nk100 else 'empty'}...'"
            )

            # 연속조회 키가 없거나 이전과 동일하면 마지막 페이지
            if not new_ctx_area_nk100 or new_ctx_area_nk100 == ctx_area_nk100:
                logging.info("마지막 페이지 도달 (연속조회 키 없음 또는 동일)")
                break

            # 다음 페이지를 위한 설정
            ctx_area_fk100 = new_ctx_area_fk100
            ctx_area_nk100 = new_ctx_area_nk100
            tr_cont = "N"  # 두 번째 페이지부터는 "N" 설정

            page += 1
            await asyncio.sleep(0.1)  # API 호출 제한 방지

        logging.info(f"미체결 주문 조회 완료: 총 {len(all_orders)}건")

        return all_orders

    @_guard_kis_mock_writer(constants.DOMESTIC_ORDER_URL)
    async def order_korea_stock(
        self,
        stock_code: str,
        order_type: str,  # "buy" 또는 "sell"
        quantity: int,
        price: int = 0,  # 0이면 시장가
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
        _token_retry_depth: int = 0,
        _throttle_retry_depth: int = 0,
    ) -> dict:
        """
        국내주식 주문 (매수/매도)

        Args:
            stock_code: 종목코드 (예: "005930")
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

        # 계좌번호 확인
        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        # TR_ID 선택
        if order_type.lower() == "buy":
            tr_id = (
                constants.DOMESTIC_ORDER_BUY_TR_MOCK
                if is_mock
                else constants.DOMESTIC_ORDER_BUY_TR
            )
            order_type_korean = "매수"
        elif order_type.lower() == "sell":
            tr_id = (
                constants.DOMESTIC_ORDER_SELL_TR_MOCK
                if is_mock
                else constants.DOMESTIC_ORDER_SELL_TR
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

        pilot = current_pilot_dispatch(
            symbol=stock_code,
            side=order_type,
            quantity=quantity,
            price=price,
            is_mock=is_mock,
            account_ref=account_reference(self._settings, (cano, acnt_prdt_cd))
            if has_pilot_dispatch()
            else None,
        )
        if pilot is not None:
            if not await is_nxt_eligible(stock_code):
                raise PermissionError("P2 requires current NXT eligibility")
            pre_send_hook = pilot_send_hook(pilot, pre_send_hook)

        # 주문 구분: 00(지정가), 01(시장가)
        ord_dvsn = "01" if price == 0 else "00"

        excg_id_dvsn_cd = (
            "NXT"
            if pilot is not None
            else await _domestic_exchange_route(stock_code, is_mock=is_mock)
        )

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "PDNO": stock_code,  # 종목코드
            "ORD_DVSN": ord_dvsn,  # 주문구분 (00:지정가, 01:시장가)
            "ORD_QTY": str(quantity),  # 주문수량
            "ORD_UNPR": str(price),  # 주문단가 (시장가일 경우 0)
            "EXCG_ID_DVSN_CD": excg_id_dvsn_cd,
        }

        logging.info(
            f"국내주식 {order_type_korean} 주문 - stock_code: {stock_code}, "
            f"수량: {quantity}주, 가격: {price if price > 0 else '시장가'}, "
            f"tr_id: {tr_id}, routing: {body['EXCG_ID_DVSN_CD']}"
        )

        # ROB-BAC: always observe the send outcome, so a gateway throttle
        # rejection (provably NOT_CREATED) can be told apart from an ambiguous
        # one. Callers that pass their own tracker keep it — their contract is
        # unchanged, and a locally created tracker is never returned.
        outcome = (
            send_outcome if send_outcome is not None else OrderSendOutcomeTracker()
        )

        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.DOMESTIC_ORDER_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="order_korea_stock",
            tr_id=tr_id,
            # ROB-645: never re-POST an order. retry_request_errors=False drops
            # timeout/network retries; max_retries_override=0 drops EGW00215/'초과'
            # and 429 re-POSTs (throttle is pre-send wait only).
            retry_request_errors=False,
            max_retries_override=0,
            # ROB-843 P1: mock-only freshness re-check fired at the actual HTTP
            # send boundary (None for live → identical behavior).
            pre_send_hook=_domestic_send_context(
                pre_send_hook,
                cano=cano,
                product=acnt_prdt_cd,
                venue=excg_id_dvsn_cd,
                quantity=body["ORD_QTY"],
                price=body["ORD_UNPR"],
                symbol=stock_code,
                side=order_type.lower(),
            ),
            send_outcome=outcome,
        )

        from .domestic_attempt import current_attempt

        attempt = current_attempt()
        if attempt is not None:
            protocol = outcome.protocol_evidence or {}
            attempt.observe(protocol.get("status_code"), js)

        witness = current_live_shadow_witness()

        def capture_final_rejection() -> None:
            # Only a response that ends this call is a witness echo, and only a
            # proven not-created outcome is a broker rejection. A 5xx body keeps
            # the outcome UNKNOWN (send_outcome.mark_provider_rejected), so it is
            # not recorded as a rejection.
            if (
                witness is not None
                and outcome.disposition is OrderSendDisposition.NOT_CREATED
            ):
                _capture_witness_echo(witness, js)

        if js.get("rt_cd") != "0":
            outcome.mark_provider_rejected()
            msg_cd = js.get("msg_cd", "")
            msg1 = js.get("msg1", "")
            _log_kis_api_failure(
                api_name="order_korea_stock",
                endpoint=constants.DOMESTIC_ORDER_URL,
                tr_id=tr_id,
                request_keys=list(body.keys()),
                msg_cd=msg_cd,
                msg1=msg1,
            )
            if pilot is not None:
                capture_final_rejection()
                raise RuntimeError("KIS P2 submit rejected or unresolved")
            if msg_cd in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    error_msg = f"{msg_cd} {msg1}"
                    logging.error(
                        "국내주식 주문 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s "
                        "(stock_code=%s, order_type=%s)",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                        stock_code,
                        order_type,
                    )
                    capture_final_rejection()
                    raise RuntimeError(error_msg)
                logging.warning(
                    "국내주식 주문 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(stock_code=%s, order_type=%s)",
                    msg_cd,
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    stock_code,
                    order_type,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                # ROB-843 P1: re-thread the hook so the token-refresh re-send
                # re-checks freshness immediately before its own HTTP mutation.
                return await self.order_korea_stock(
                    stock_code,
                    order_type,
                    quantity,
                    price,
                    is_mock,
                    pre_send_hook=pre_send_hook,
                    send_outcome=send_outcome,
                    _token_retry_depth=_token_retry_depth + 1,
                    _throttle_retry_depth=_throttle_retry_depth,
                )

            # ROB-BAC: a gateway per-second throttle rejection is declined
            # *before* the order engine — the <500 response with rt_cd != "0"
            # and no ODNO proves no order exists, so a bounded re-POST carries
            # no double-submit risk. ROB-645's "never re-POST" still governs
            # every ambiguous outcome: the NOT_CREATED check below excludes the
            # 5xx-with-body case, and timeouts never reach here at all.
            if is_provider_throttle_reject(msg_cd, msg1):
                emit_throttle_protocol_evidence(
                    order_surface="domestic",
                    provider_message_code=msg_cd,
                    outcome=outcome,
                )
                if outcome.disposition is not OrderSendDisposition.NOT_CREATED:
                    logging.error(
                        "국내주식 주문 초당한도 거절이나 결과 불확정(http=%s) - "
                        "fail-closed (stock_code=%s, order_type=%s)",
                        outcome.last_http_status,
                        stock_code,
                        order_type,
                    )
                elif _throttle_retry_depth < MAX_THROTTLE_RESUBMITS:
                    delay = throttle_backoff_seconds(_throttle_retry_depth)
                    logging.warning(
                        "국내주식 주문 초당 거래건수 초과(%s) - %.2fs 후 재전송(%d/%d) "
                        "(stock_code=%s, order_type=%s)",
                        msg_cd,
                        delay,
                        _throttle_retry_depth + 1,
                        MAX_THROTTLE_RESUBMITS,
                        stock_code,
                        order_type,
                    )
                    await asyncio.sleep(delay)
                    return await self.order_korea_stock(
                        stock_code,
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
                        "국내주식 주문 초당한도 재전송 캡(%d) 초과 - fail-closed "
                        "(stock_code=%s, order_type=%s)",
                        MAX_THROTTLE_RESUBMITS,
                        stock_code,
                        order_type,
                    )

            capture_final_rejection()

            error_msg = f"{msg_cd} {msg1}"
            raise RuntimeError(error_msg)

        if witness is not None:
            _capture_witness_echo(witness, js)

        output = js.get("output", {})

        ack = None
        if attempt is not None and attempt.expects_order_ack:
            from .domestic_attempt import DomesticAcknowledgmentAmbiguous

            ack = attempt.acknowledgment
            if ack is None:
                raise DomesticAcknowledgmentAmbiguous("KIS order identity is ambiguous")

        result = {
            "odno": ack.order_id if ack else output.get("ODNO") or output.get("ORD_NO"),
            "ord_tmd": output.get("ORD_TMD"),  # 주문시각
            "msg": js.get("msg1"),  # 응답메시지
            # ROB-843: preserve the provider-verified accepted contract. This
            # point is reached only when rt_cd == "0" (non-zero raised above);
            # carrying it forward lets the kis_mock result boundary prove
            # provider acceptance instead of inferring success from an ID alone.
            "rt_cd": js.get("rt_cd"),
            "msg_cd": js.get("msg_cd"),
        }
        if ack is not None:
            result["krx_fwdg_ord_orgno"] = ack.branch_no
        if pilot is not None:
            result["krx_fwdg_ord_orgno"] = output.get("KRX_FWDG_ORD_ORGNO")
            if result["odno"] and outcome.last_http_status is not None:
                outcome.mark_accepted()

        logging.info(
            f"국내주식 주문 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )

        return result

    async def sell_korea_stock(
        self,
        stock_code: str,
        quantity: int,
        price: int = 0,  # 0이면 시장가
        is_mock: bool = False,
    ) -> dict:
        """
        국내주식 매도 주문 편의 메서드

        Args:
            stock_code: 종목코드
            quantity: 매도 수량
            price: 매도 가격 (0이면 시장가)
            is_mock: 모의투자 여부

        Returns:
            주문 결과
        """
        return await self.order_korea_stock(
            stock_code, "sell", quantity, price, is_mock
        )

    @_guard_kis_mock_writer(
        constants.DOMESTIC_ORDER_CANCEL_URL, operation="followup_cancel"
    )
    async def cancel_korea_order(
        self,
        order_number: str,
        stock_code: str,
        quantity: int,
        price: int,
        order_type: str,  # "buy" 또는 "sell"
        is_mock: bool = False,
        krx_fwdg_ord_orgno: str | None = None,
        *,
        pre_send_hook: PreSendHook | None = None,
        _token_retry_depth: int = 0,
    ) -> dict:
        """
        국내주식 주문 취소

        Args:
            order_number: 취소할 원주문번호
            stock_code: 종목코드
            quantity: 주문 수량
            price: 주문 단가
            order_type: "buy"(매수) 또는 "sell"(매도)
            is_mock: True면 모의투자, False면 실전투자
            krx_fwdg_ord_orgno: 한국거래소전송주문조직번호

        Returns:
            취소 결과 딕셔너리
            - odno: 주문번호
            - ord_tmd: 주문시각
            - msg: 응답메시지
        """
        await self._parent._ensure_token()

        # 계좌번호 확인
        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        tr_id = (
            constants.DOMESTIC_ORDER_CANCEL_TR_MOCK
            if is_mock
            else constants.DOMESTIC_ORDER_CANCEL_TR
        )

        hdr = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }

        # 주문구분: 00(지정가)
        ord_dvsn = "00"

        # 매도매수구분: 매도(01), 매수(02) - 취소할 주문과 동일하게 (검증용)
        if order_type.lower() not in ("sell", "buy"):
            raise ValueError(
                f"order_type은 'buy' 또는 'sell'이어야 합니다: {order_type}"
            )

        resolved_kis_orgno = None
        if krx_fwdg_ord_orgno is not None:
            explicit_orgno = str(krx_fwdg_ord_orgno).strip()
            if explicit_orgno:
                resolved_kis_orgno = explicit_orgno

        pilot = current_pilot_dispatch(
            symbol=stock_code,
            side=order_type,
            quantity=quantity,
            price=price,
            is_mock=is_mock,
            order_no=order_number,
            branch_no=resolved_kis_orgno,
            account_ref=account_reference(self._settings, (cano, acnt_prdt_cd))
            if has_pilot_dispatch()
            else None,
        )
        if pilot is not None:
            pre_send_hook = pilot_send_hook(pilot, pre_send_hook)

        if resolved_kis_orgno is None:
            resolved_kis_orgno = await self._resolve_korea_order_orgno(
                order_number=order_number,
                stock_code=stock_code,
                is_mock=is_mock,
            )

        excg_id_dvsn_cd = (
            "NXT"
            if pilot is not None
            else await _domestic_exchange_route(stock_code, is_mock=is_mock)
        )

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": resolved_kis_orgno,  # 한국거래소전송주문직번호
            "ORGN_ODNO": order_number,  # 원주문번호
            "ORD_DVSN": ord_dvsn,  # 주문구분
            "RVSE_CNCL_DVSN_CD": "02",  # 정정취소구분코드 (01:정정, 02:취소)
            "ORD_QTY": str(quantity),  # 주문수량
            "ORD_UNPR": str(price),  # 주문단가
            "QTY_ALL_ORD_YN": "Y" if pilot is not None else "N",
            "EXCG_ID_DVSN_CD": excg_id_dvsn_cd,
        }

        logging.info(
            f"국내주식 주문 취소 - stock_code: {stock_code}, 주문번호: {order_number}, "
            f"tr_id: {tr_id}, routing: {body['EXCG_ID_DVSN_CD']}, "
            f"KRX_FWDG_ORD_ORGNO: {body['KRX_FWDG_ORD_ORGNO']}"
        )

        from .domestic_attempt import current_attempt

        attempt = current_attempt()
        outcome = OrderSendOutcomeTracker() if attempt is not None else None
        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.DOMESTIC_ORDER_CANCEL_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="cancel_korea_order",
            tr_id=tr_id,
            # ROB-645: cancel is by order-number so a re-POST is relatively benign,
            # but keep the no-double-submit policy uniform across order mutations.
            retry_request_errors=False,
            max_retries_override=0,
            pre_send_hook=_domestic_send_context(
                pre_send_hook,
                cano=cano,
                product=acnt_prdt_cd,
                venue=excg_id_dvsn_cd,
                quantity=body["ORD_QTY"],
                price=body["ORD_UNPR"],
                symbol=stock_code,
                side=order_type.lower(),
                original_order_no=body["ORGN_ODNO"],
                branch_no=body["KRX_FWDG_ORD_ORGNO"],
            ),
            **({"send_outcome": outcome} if outcome is not None else {}),
        )

        if attempt is not None and outcome is not None:
            protocol = outcome.protocol_evidence or {}
            attempt.observe(protocol.get("status_code"), js)

        if js.get("rt_cd") != "0":
            msg_cd = js.get("msg_cd", "")
            msg1 = js.get("msg1", "")
            if pilot is not None:
                raise RuntimeError("KIS P2 cancel rejected or unresolved")
            if msg_cd in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    error_msg = f"{msg_cd} {msg1}"
                    logging.error(
                        "국내주식 취소 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s "
                        "(order_number=%s, stock_code=%s)",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                        order_number,
                        stock_code,
                    )
                    raise RuntimeError(error_msg)
                logging.warning(
                    "국내주식 취소 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(order_number=%s, stock_code=%s)",
                    msg_cd,
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    order_number,
                    stock_code,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                return await self.cancel_korea_order(
                    order_number,
                    stock_code,
                    quantity,
                    price,
                    order_type,
                    is_mock,
                    resolved_kis_orgno,
                    pre_send_hook=pre_send_hook,
                    _token_retry_depth=_token_retry_depth + 1,
                )

            error_msg = f"{msg_cd} {msg1}"
            logging.error(f"주문 취소 실패: {error_msg}")
            raise RuntimeError(error_msg)

        output = js.get("output", {})

        result = {
            "odno": output.get("ODNO") or output.get("ORD_NO"),  # 주문번호
            "ord_tmd": output.get("ORD_TMD"),  # 주문시각
            "msg": js.get("msg1"),  # 응답메시지
        }
        if pilot is not None:
            result["odno"] = output.get("odno") or result["odno"]
            result["ord_tmd"] = output.get("ord_tmd") or result["ord_tmd"]

        logging.info(
            f"주문 취소 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )

        return result

    async def inquire_daily_order_domestic(
        self,
        start_date: str,
        end_date: str,
        stock_code: str = "",
        side: str = "00",
        order_number: str = "",
        is_mock: bool = False,
        max_pages: int = 100,
        inter_page_delay: float = 0.1,
        stop_when_no_new_rows: bool = False,
        *,
        require_complete: bool = False,
        p2_account_ref: str | None = None,
        response_meta: dict[str, Any] | None = None,
    ) -> list[dict]:
        """
        국내주식 일별 체결조회 (주문 히스토리)

        Args:
            start_date: 조회 시작일자 (YYYYMMDD)
            end_date: 조회 종료일자 (YYYYMMDD)
            stock_code: 종목코드 (6자리), 공백이면 전체 조회
            side: 매도매수구분 (00:전체, 01:매도, 02:매수)
            order_number: 주문번호 (특정 주문만 조회 시)
            is_mock: True면 모의투자, False면 실전투자
            max_pages: 최대 조회 페이지 수
            inter_page_delay: 연속조회 페이지 사이 sleep(초). KIS 19 req/s rate
                limiter가 이미 페이싱하므로 이중 스로틀 — 표시 경로는 0.0을 넘긴다
                (ROB-903). reconcile/fill-evidence 경로는 기본 0.1 유지.
            stop_when_no_new_rows: True면 non-empty 페이지가 새 주문행(odno)을 더하지
                못하는 순간 중단(KIS 중복행 연속조회 runaway 방지). 이미 모든 고유 행을
                수집한 시점이라 증거 손실 없음. 기본 False(현행 exhaustive) — reconcile
                경로는 기본값 유지.
            response_meta: 주면 마지막 응답의 ``msg_cd`` 를 담아 준다(읽기 사유 기록용,
                hk 8682). 조회 동작은 바뀌지 않는다.

        Returns:
            체결 주문 목록 (list of dict)

            실 응답 키 (TTTC8001R, 2026-06-10 read-only 라이브 프로브로 확정):
            - odno: 주문번호
            - orgn_odno: 원주문번호 (정정/취소 확인 행이 원주문을 가리킴)
            - sll_buy_dvsn_cd / sll_buy_dvsn_cd_name: 매도매수구분 (취소 확인
              행은 '매수취소'/'매도취소' 형태의 이름을 가짐)
            - pdno / prdt_name: 종목코드 / 상품명
            - ord_qty / ord_unpr: 주문수량 / 주문단가
            - tot_ccld_qty / tot_ccld_amt: 총체결수량 / 총체결금액
            - rmn_qty: 잔여수량 (> 0 이면 주문 생존)
            - rjct_qty: 거부수량 (미체결 day order는 EOD에 rjct_qty == ord_qty)
            - cncl_yn: 취소 여부 플래그
            - excg_id_dvsn_cd: 거래소 구분 (SOR/KRX/...)
            - ord_dt / ord_tmd: 주문일자 / 주문시각
            (체결가격은 fill_evidence가 avg_prvs → ccld_unpr → tot_ccld_amt
            순으로 해석한다.)

            주의 (ROB-487 실측):
            - prcs_stat_name / rvse_cncl_dvsn_cd / rvse_cncl_dvsn_name 키는
              실 응답에 존재하지 않는다.
            - 조회 윈도우(INQR_STRT_DT~INQR_END_DT)는 **주문일** 기준이다 —
              전일 주문/체결은 전일을 포함한 윈도우로만 보인다.
            - 페이지네이션이 동일 행을 중복 반환할 수 있다(실측: 모든 행 2회)
              — 소비자는 dedupe 필요 (fill_evidence._dedupe_rows 참고).
        """
        if require_complete and stop_when_no_new_rows:
            raise ValueError(
                "complete KIS daily order history forbids display early exit"
            )
        await self._parent._ensure_token()

        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)
        if p2_account_ref is not None and (
            is_mock
            or p2_account_ref != account_reference(self._settings, (cano, acnt_prdt_cd))
        ):
            raise PermissionError("P2 daily order account binding changed")

        tr_id = (
            constants.DOMESTIC_DAILY_ORDER_TR_MOCK
            if is_mock
            else constants.DOMESTIC_DAILY_ORDER_TR
        )

        all_orders = []
        seen_order_keys: set[str] = set()
        ctx_area_fk100 = ""
        ctx_area_nk100 = ""
        tr_cont = ""
        page = 1
        page_limit = max(1, int(max_pages))
        truncated = False
        seen_cursors: set[tuple[str, str]] = set()
        token_retry_count = 0
        max_token_retries = 3
        transient_retry_count = 0
        inquiry_restart_count = 0

        logging.info(f"국내주식 체결조회 시작 - {start_date} ~ {end_date}")

        while page <= page_limit:
            hdr = self._parent._hdr_base | {
                "authorization": f"Bearer {self._settings.kis_access_token}",
                "tr_id": tr_id,
                "tr_cont": tr_cont,
            }

            params = {
                "CANO": cano,
                "ACNT_PRDT_CD": acnt_prdt_cd,
                "INQR_STRT_DT": start_date,
                "INQR_END_DT": end_date,
                "SLL_BUY_DVSN_CD": side,
                "PDNO": stock_code,
                "CCLD_DVSN": "00",
                "INQR_DVSN": "00",
                "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "",
                "ORD_GNO_BRNO": "",
                "ODNO": order_number,
                "EXCG_ID_DVSN_CD": "ALL",
                "CTX_AREA_FK100": ctx_area_fk100,
                "CTX_AREA_NK100": ctx_area_nk100,
            }

            logging.info(
                f"페이지 {page} 조회 (tr_cont: '{tr_cont}', NK100: '{ctx_area_nk100[:20] if ctx_area_nk100 else 'empty'}...')"
            )

            request = (
                self._parent._request_with_rate_limit_with_headers
                if require_complete
                else self._parent._request_with_rate_limit
            )
            response = await request(
                "GET",
                self._parent._kis_url(constants.DOMESTIC_DAILY_ORDER_URL),
                headers=hdr,
                params=params,
                timeout=10,
                api_name="inquire_daily_order_domestic",
                tr_id=tr_id,
            )
            js, response_headers = response if require_complete else (response, {})
            if response_meta is not None:
                response_meta["msg_cd"] = js.get("msg_cd")

            if js.get("rt_cd") != "0":
                if js.get("msg_cd") in ["EGW00123", "EGW00121"]:
                    token_retry_count += 1
                    if token_retry_count >= max_token_retries:
                        error_msg = f"{js.get('msg_cd')} {js.get('msg1')} (token retry limit exceeded)"
                        logging.error(f"국내주식 체결조회 실패: {error_msg}")
                        raise RuntimeError(error_msg)
                    await self._parent._token_manager.clear_token(
                        hdr["authorization"].removeprefix("Bearer ")
                    )
                    await self._parent._ensure_token()
                    continue

                if js.get("msg_cd") in constants.RETRYABLE_MSG_CODES:
                    if page > 1 and js.get("msg_cd") == "SYDB0050":
                        if inquiry_restart_count < constants.RETRYABLE_MAX_ATTEMPTS:
                            inquiry_restart_count += 1
                            logging.warning(
                                "국내주식 체결조회 continuation SYDB0050 — 전체 조회를 다시 시작합니다 "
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
                            seen_cursors.clear()
                            ctx_area_fk100 = ""
                            ctx_area_nk100 = ""
                            tr_cont = ""
                            page = 1
                            transient_retry_count = 0
                            continue

                        incomplete_msg = (
                            "KIS domestic daily order history incomplete: full inquiry "
                            f"restarts exhausted at page={page} "
                            f"(accumulated={len(all_orders)}, "
                            f"msg_cd={js.get('msg_cd')}) for {start_date}~{end_date}"
                        )
                        logging.error(incomplete_msg)
                        raise RuntimeError(incomplete_msg)

                    transient_retry_count += 1
                    if transient_retry_count < constants.RETRYABLE_MAX_ATTEMPTS:
                        logging.warning(
                            "국내주식 체결조회 transient 에러 (시도 %d/%d): %s %s",
                            transient_retry_count,
                            constants.RETRYABLE_MAX_ATTEMPTS,
                            js.get("msg_cd"),
                            js.get("msg1"),
                        )
                        await asyncio.sleep(
                            constants.RETRYABLE_BASE_DELAY * transient_retry_count
                        )
                        continue

                error_msg = f"{js.get('msg_cd')} {js.get('msg1')}"
                logging.error(f"국내주식 체결조회 실패: {error_msg}")
                raise RuntimeError(error_msg)

            orders = js.get("output1", [])
            if require_complete:
                if not isinstance(js.get("output1"), list) or any(
                    not isinstance(order, dict) for order in orders
                ):
                    raise RuntimeError(
                        "KIS daily order history returned malformed rows"
                    )
                continuation = response_headers.get("tr_cont")
                if continuation not in {"M", "F", "D", "E"}:
                    raise RuntimeError(
                        "KIS daily order history has unknown continuation"
                    )
                all_orders.extend(orders)
                if continuation in {"D", "E"}:
                    break
                cursor = (js.get("ctx_area_fk100"), js.get("ctx_area_nk100"))
                if (
                    not all(isinstance(value, str) for value in cursor)
                    or not cursor[1].strip()
                    or cursor in seen_cursors
                    or not orders
                ):
                    raise RuntimeError("KIS daily order history has an invalid cursor")
                seen_cursors.add(cursor)
                ctx_area_fk100, ctx_area_nk100 = cursor
                tr_cont = "N"
                page += 1
                if page > page_limit:
                    truncated = True
                    break
                if inter_page_delay > 0:
                    await asyncio.sleep(inter_page_delay)
                continue

            if not orders:
                logging.info(f"페이지 {page}에서 더 이상 주문이 없음")
                break

            # ROB-903: display path halts once a page adds no new order rows
            # (KIS duplicate-cursor runaway). All unique rows already collected →
            # no fill evidence lost. Reconcile keeps the default (exhaustive).
            if stop_when_no_new_rows:
                page_keys = {
                    key for o in orders if (key := _domestic_order_key(o)) is not None
                }
                if page_keys and page_keys <= seen_order_keys:
                    logging.info("연속조회 새 주문행 없음 — 조기 종료(display)")
                    break
                seen_order_keys |= page_keys

            all_orders.extend(orders)
            logging.info(
                f"페이지 {page}: {len(orders)}건 조회 (누적: {len(all_orders)}건)"
            )

            new_ctx_area_fk100 = js.get("ctx_area_fk100", "")
            new_ctx_area_nk100 = js.get("ctx_area_nk100", "")

            if not new_ctx_area_nk100 or new_ctx_area_nk100 == ctx_area_nk100:
                logging.info("마지막 페이지 도달 (연속조회 키 없음 또는 동일)")
                break

            ctx_area_fk100 = new_ctx_area_fk100
            ctx_area_nk100 = new_ctx_area_nk100
            tr_cont = "N"

            page += 1
            if page > page_limit:
                truncated = True
                break
            if inter_page_delay > 0:
                await asyncio.sleep(inter_page_delay)

        if truncated:
            raise RuntimeError(
                "KIS domestic daily order history truncated "
                f"at max_pages={page_limit} for {start_date}~{end_date}"
            )

        logging.info(f"국내주식 체결조회 완료: 총 {len(all_orders)}건")
        return all_orders

    @_guard_kis_mock_writer(
        constants.DOMESTIC_ORDER_CANCEL_URL, operation="followup_modify"
    )
    async def modify_korea_order(
        self,
        order_number: str,
        stock_code: str,
        quantity: int,
        new_price: int,
        is_mock: bool = False,
        krx_fwdg_ord_orgno: str | None = None,
        *,
        pre_send_hook: PreSendHook | None = None,
        _token_retry_depth: int = 0,
    ) -> dict:
        """
        국내주식 주문 정정 (가격/수량 변경)

        Args:
            order_number: 정정할 원주문번호
            stock_code: 종목코드 (6자리)
            quantity: 새 주문수량
            new_price: 새 주문단가
            is_mock: True면 모의투자, False면 실전투자
            krx_fwdg_ord_orgno: 한국거래소전송주문조직번호

        Returns:
            정정 결과 딕셔너리
            - odno: 주문번호
            - ord_tmd: 주문시각
            - msg: 응답메시지
        """
        await self._parent._ensure_token()

        cano, acnt_prdt_cd = resolve_kis_account_parts(self._settings)

        tr_id = (
            constants.DOMESTIC_ORDER_CANCEL_TR_MOCK
            if is_mock
            else constants.DOMESTIC_ORDER_CANCEL_TR
        )

        hdr = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }

        resolved_kis_orgno = None
        if krx_fwdg_ord_orgno is not None:
            explicit_orgno = str(krx_fwdg_ord_orgno).strip()
            if explicit_orgno:
                resolved_kis_orgno = explicit_orgno

        if resolved_kis_orgno is None:
            resolved_kis_orgno = await self._resolve_korea_order_orgno(
                order_number=order_number,
                stock_code=stock_code,
                is_mock=is_mock,
            )

        excg_id_dvsn_cd = await _domestic_exchange_route(stock_code, is_mock=is_mock)

        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": resolved_kis_orgno,
            "ORGN_ODNO": order_number,
            "ORD_DVSN": "00",  # 주문구분 (00:지정가)
            "RVSE_CNCL_DVSN_CD": "01",  # 정정취소구분코드 (01:정정, 02:취소)
            "ORD_QTY": str(quantity),
            "ORD_UNPR": str(new_price),
            "QTY_ALL_ORD_YN": "Y",
            "EXCG_ID_DVSN_CD": excg_id_dvsn_cd,
        }

        logging.info(
            f"국내주식 주문 정정 - stock_code: {stock_code}, 주문번호: {order_number}, "
            f"tr_id: {tr_id}, routing: {body['EXCG_ID_DVSN_CD']}, "
            f"KRX_FWDG_ORD_ORGNO: {body['KRX_FWDG_ORD_ORGNO']}"
        )

        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(constants.DOMESTIC_ORDER_CANCEL_URL),
            headers=hdr,
            json_body=body,
            timeout=10,
            api_name="modify_korea_order",
            tr_id=tr_id,
            # ROB-645: a re-applied modify can double-mutate an already-modified
            # order, so it must not be re-POSTed either.
            retry_request_errors=False,
            max_retries_override=0,
            # ROB-1263 r2: the per-POST seam the other two mutations already had.
            # Live callers pass nothing, so this stays ``None`` and the live
            # request is byte-identical to before.
            pre_send_hook=pre_send_hook,
        )

        if js.get("rt_cd") != "0":
            msg_cd = js.get("msg_cd", "")
            msg1 = js.get("msg1", "")
            if msg_cd in ["EGW00123", "EGW00121"]:
                if _token_retry_depth >= _MAX_TOKEN_REFRESH_RESUBMITS:
                    error_msg = f"{msg_cd} {msg1}"
                    logging.error(
                        "국내주식 정정 토큰 재발급 재전송 캡(%d) 초과 - fail-closed: %s "
                        "(order_number=%s, stock_code=%s)",
                        _MAX_TOKEN_REFRESH_RESUBMITS,
                        error_msg,
                        order_number,
                        stock_code,
                    )
                    raise RuntimeError(error_msg)
                logging.warning(
                    "국내주식 정정 토큰 만료(%s) - 토큰 재발급 후 재전송(%d/%d) "
                    "(order_number=%s, stock_code=%s)",
                    msg_cd,
                    _token_retry_depth + 1,
                    _MAX_TOKEN_REFRESH_RESUBMITS,
                    order_number,
                    stock_code,
                )
                await self._parent._token_manager.clear_token(
                    hdr["authorization"].removeprefix("Bearer ")
                )
                await self._parent._ensure_token()
                # ROB-1263 r2: re-thread the hook so the token-refresh re-send
                # re-proves the boundary before its own HTTP mutation, exactly
                # as place/cancel already do.
                return await self.modify_korea_order(
                    order_number,
                    stock_code,
                    quantity,
                    new_price,
                    is_mock,
                    resolved_kis_orgno,
                    pre_send_hook=pre_send_hook,
                    _token_retry_depth=_token_retry_depth + 1,
                )

            error_msg = f"{msg_cd} {msg1}"
            logging.error(f"주문 정정 실패: {error_msg}")
            raise RuntimeError(error_msg)

        output = js.get("output", {})

        result = {
            "odno": output.get("ODNO") or output.get("ORD_NO"),
            "ord_tmd": output.get("ORD_TMD"),
            "msg": js.get("msg1"),
        }

        logging.info(
            f"주문 정정 완료 - 주문번호: {result['odno']}, 시각: {result['ord_tmd']}"
        )
        return result

"""KIS US day-market (주간거래) limit order, cancel and 1-level quote (hk 7422).

Source of truth: the KIS official samples in
https://github.com/koreainvestment/open-trading-api
- ``examples_llm/overseas_stock/daytime_order/daytime_order.py`` —
  ``POST /uapi/overseas-stock/v1/trading/daytime-order``, TR ``TTTS6036U`` (buy)
  / ``TTTS6037U`` (sell), body CANO, ACNT_PRDT_CD, OVRS_EXCG_CD, PDNO, ORD_QTY,
  OVRS_ORD_UNPR, CTAC_TLNO, MGCO_APTM_ODNO, ORD_SVR_DVSN_CD "0", ORD_DVSN "00"
  (day-market orders are limit only).
- ``examples_llm/overseas_stock/daytime_order_rvsecncl/daytime_order_rvsecncl.py``
  — ``POST /uapi/overseas-stock/v1/trading/daytime-order-rvsecncl``, TR
  ``TTTS6038U``, RVSE_CNCL_DVSN_CD "02" cancels the original order ORGN_ODNO.
- ``examples_llm/overseas_stock/inquire_asking_price/inquire_asking_price.py`` —
  ``GET /uapi/overseas-price/v1/quotations/inquire-asking-price``, TR
  ``HHDFS76200100``; EXCD ``BAQ``/``BAY``/``BAA`` are the Nasdaq/NYSE/AMEX
  day-market books (``pbid1``/``pask1``/``vbid1``/``vask1``).

Live only: the KIS mock server has no day-market TR, so a mock client is
refused before any request. Mutations never re-POST: transport retries are
disabled and a token-expiry or throttle response surfaces as a rejection
whose send disposition the caller reads from the outcome tracker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal

from app.core.symbol import to_kis_symbol

from .account_no import resolve_kis_account_parts
from .pre_send import PreSendHook
from .send_outcome import OrderSendDisposition, OrderSendOutcomeTracker

if TYPE_CHECKING:
    from .protocols import KISClientProtocol

DAYTIME_ORDER_URL = "/uapi/overseas-stock/v1/trading/daytime-order"
DAYTIME_ORDER_BUY_TR = "TTTS6036U"
DAYTIME_ORDER_SELL_TR = "TTTS6037U"
DAYTIME_CANCEL_URL = "/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl"
DAYTIME_CANCEL_TR = "TTTS6038U"
ASKING_PRICE_URL = "/uapi/overseas-price/v1/quotations/inquire-asking-price"
ASKING_PRICE_TR = "HHDFS76200100"

# Order exchange code (OVRS_EXCG_CD) -> day-market quote exchange code (EXCD).
DAYTIME_QUOTE_EXCD = {"NASD": "BAQ", "NYSE": "BAY", "AMEX": "BAA"}

SendStatus = Literal["accepted", "rejected", "unknown"]


class DaytimeClientError(RuntimeError):
    """A day-market request could not be made or read."""


@dataclass(frozen=True, slots=True)
class DaytimeSendResult:
    """Outcome of one day-market order or cancel POST.

    ``status`` is ``accepted`` only for ``rt_cd == "0"`` with an order number,
    ``rejected`` only when the send boundary proves no order was created, and
    ``unknown`` otherwise. ``unknown`` is never re-sent.
    """

    status: SendStatus
    order_no: str | None = None
    branch_no: str | None = None
    order_time: str | None = None
    msg_cd: str | None = None
    message: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DaytimeBook:
    bid: Decimal
    ask: Decimal
    bid_size: int
    ask_size: int
    last: Decimal | None
    provider_date: str | None
    provider_time: str | None
    korean_date: str | None = None
    korean_time: str | None = None


def _decimal(value: Any) -> Decimal | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _whole(value: Any) -> int | None:
    parsed = _decimal(value)
    if parsed is None or parsed != parsed.to_integral_value():
        return None
    return int(parsed)


def daytime_limit_price(price: Decimal) -> Decimal:
    if not price.is_finite() or price <= 0:
        raise ValueError("day-market limit price must be positive")
    wire_price = price.quantize(Decimal("0.01"))
    if wire_price <= 0:
        raise ValueError("day-market limit price rounds to zero")
    return wire_price


def classify_send_response(
    js: dict[str, Any], outcome: OrderSendOutcomeTracker
) -> DaytimeSendResult:
    """Classify a day-market POST response with the HTTP send disposition."""
    output = js.get("output") if isinstance(js.get("output"), dict) else {}
    order_no = str(output.get("ODNO") or "").strip() or None
    branch = str(output.get("KRX_FWDG_ORD_ORGNO") or "").strip() or None
    common = {
        "order_no": order_no,
        "branch_no": branch,
        "order_time": str(output.get("ORD_TMD") or "").strip() or None,
        "msg_cd": js.get("msg_cd"),
        "message": js.get("msg1"),
        "raw": {key: js.get(key) for key in ("rt_cd", "msg_cd", "msg1")}
        | {"output": dict(output)},
    }
    if js.get("rt_cd") == "0" and order_no is not None:
        outcome.mark_accepted()
        return DaytimeSendResult("accepted", **common)
    if js.get("rt_cd") not in (None, "", "0") and order_no is None:
        outcome.mark_provider_rejected()
        if outcome.disposition is OrderSendDisposition.NOT_CREATED:
            return DaytimeSendResult("rejected", **common)
    outcome.mark_unknown()
    return DaytimeSendResult("unknown", **common)


class OverseasDaytimeClient:
    """Thin day-market transport over an existing live ``KISClient``."""

    def __init__(self, parent: KISClientProtocol) -> None:
        if getattr(parent, "_is_mock_client", False):
            raise PermissionError("KIS day-market orders are live-only")
        self._parent = parent

    @property
    def _settings(self) -> Any:
        return self._parent._settings

    async def _post(
        self,
        url: str,
        tr_id: str,
        body: dict[str, Any],
        *,
        api_name: str,
        pre_send_hook: PreSendHook | None,
        outcome: OrderSendOutcomeTracker,
    ) -> DaytimeSendResult:
        await self._parent._ensure_token()
        headers = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": tr_id,
        }
        js = await self._parent._request_with_rate_limit(
            "POST",
            self._parent._kis_url(url),
            headers=headers,
            json_body=body,
            timeout=10,
            api_name=api_name,
            tr_id=tr_id,
            retry_request_errors=False,
            max_retries_override=0,
            pre_send_hook=pre_send_hook,
            send_outcome=outcome,
        )
        if not isinstance(js, dict):
            outcome.mark_unknown()
            return DaytimeSendResult("unknown")
        return classify_send_response(js, outcome)

    async def place_limit(
        self,
        *,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange_code: str,
        quantity: int,
        price: Decimal,
        pre_send_hook: PreSendHook | None,
        outcome: OrderSendOutcomeTracker,
    ) -> DaytimeSendResult:
        if side not in ("buy", "sell"):
            raise ValueError("day-market side must be buy or sell")
        if exchange_code not in DAYTIME_QUOTE_EXCD:
            raise ValueError("day-market orders support NASD, NYSE and AMEX only")
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("day-market quantity must be a positive integer")
        cano, product = resolve_kis_account_parts(self._settings)
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": product,
            "OVRS_EXCG_CD": exchange_code,
            "PDNO": to_kis_symbol(symbol),
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": format(daytime_limit_price(price), "f"),
            "CTAC_TLNO": "",
            "MGCO_APTM_ODNO": "",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",
        }
        tr_id = DAYTIME_ORDER_BUY_TR if side == "buy" else DAYTIME_ORDER_SELL_TR
        return await self._post(
            DAYTIME_ORDER_URL,
            tr_id,
            body,
            api_name="daytime_order_overseas",
            pre_send_hook=pre_send_hook,
            outcome=outcome,
        )

    async def cancel(
        self,
        *,
        order_no: str,
        symbol: str,
        exchange_code: str,
        quantity: int,
        pre_send_hook: PreSendHook | None,
        outcome: OrderSendOutcomeTracker,
    ) -> DaytimeSendResult:
        if exchange_code not in DAYTIME_QUOTE_EXCD:
            raise ValueError("day-market cancels support NASD, NYSE and AMEX only")
        if not order_no.strip():
            raise ValueError("cancel requires the original order number")
        cano, product = resolve_kis_account_parts(self._settings)
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": product,
            "OVRS_EXCG_CD": exchange_code,
            "PDNO": to_kis_symbol(symbol),
            "ORGN_ODNO": order_no,
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": "0",
            "CTAC_TLNO": "",
            "MGCO_APTM_ODNO": "",
            "ORD_SVR_DVSN_CD": "0",
        }
        return await self._post(
            DAYTIME_CANCEL_URL,
            DAYTIME_CANCEL_TR,
            body,
            api_name="daytime_cancel_overseas",
            pre_send_hook=pre_send_hook,
            outcome=outcome,
        )

    async def asking_price(self, *, symbol: str, exchange_code: str) -> DaytimeBook:
        excd = DAYTIME_QUOTE_EXCD.get(exchange_code)
        if excd is None:
            raise ValueError("day-market quotes support NASD, NYSE and AMEX only")
        await self._parent._ensure_token()
        headers = self._parent._hdr_base | {
            "authorization": f"Bearer {self._settings.kis_access_token}",
            "tr_id": ASKING_PRICE_TR,
        }
        js = await self._parent._request_with_rate_limit(
            "GET",
            self._parent._kis_url(ASKING_PRICE_URL),
            headers=headers,
            params={"AUTH": "", "EXCD": excd, "SYMB": to_kis_symbol(symbol)},
            timeout=10,
            api_name="inquire_overseas_asking_price",
            tr_id=ASKING_PRICE_TR,
        )
        return parse_asking_price(js)


def parse_asking_price(js: dict[str, Any]) -> DaytimeBook:
    """Parse the documented ``output1``/``output2`` of HHDFS76200100."""
    if not isinstance(js, dict) or js.get("rt_cd") != "0":
        raise DaytimeClientError("day-market quote request was not accepted")
    merged: dict[str, Any] = {}
    for key in ("output1", "output2"):
        part = js.get(key)
        if isinstance(part, list):
            part = part[0] if part else {}
        if isinstance(part, dict):
            merged |= part
    bid, ask = _decimal(merged.get("pbid1")), _decimal(merged.get("pask1"))
    bid_size, ask_size = _whole(merged.get("vbid1")), _whole(merged.get("vask1"))
    if bid is None or ask is None or bid_size is None or ask_size is None:
        raise DaytimeClientError("day-market quote lacks a top level")
    return DaytimeBook(
        bid=bid,
        ask=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        last=_decimal(merged.get("last")),
        provider_date=str(merged.get("dymd") or "").strip() or None,
        provider_time=str(merged.get("dhms") or "").strip() or None,
        korean_date=str(merged.get("kymd") or "").strip() or None,
        korean_time=str(merged.get("khms") or "").strip() or None,
    )

"""KIS day-market transport against the official sample's request shape."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.brokers.kis.overseas_daytime import (
    ASKING_PRICE_TR,
    ASKING_PRICE_URL,
    DAYTIME_CANCEL_TR,
    DAYTIME_CANCEL_URL,
    DAYTIME_ORDER_BUY_TR,
    DAYTIME_ORDER_SELL_TR,
    DAYTIME_ORDER_URL,
    DaytimeClientError,
    OverseasDaytimeClient,
    classify_send_response,
    parse_asking_price,
)
from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker

from .fakes import FIXTURE


class FakeParent:
    _is_mock_client = False

    def __init__(self, response, *, status: int = 200, raise_exc=None):
        self._settings = SimpleNamespace(
            kis_access_token="token", kis_account_no="12345678-01"
        )
        self._hdr_base = {"appkey": "k"}
        self.response = response
        self.status = status
        self.raise_exc = raise_exc
        self.calls = []

    async def _ensure_token(self):
        return None

    def _kis_url(self, path):
        return f"https://openapi.koreainvestment.com:9443{path}"

    async def _request_with_rate_limit(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        hook = kwargs.get("pre_send_hook")
        if hook is not None:
            await hook()
        outcome = kwargs.get("send_outcome")
        if outcome is not None:
            outcome.mark_dispatched()
            outcome.mark_http_response(self.status)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "tr_id"), [("buy", DAYTIME_ORDER_BUY_TR), ("sell", DAYTIME_ORDER_SELL_TR)]
)
async def test_place_limit_posts_the_documented_body(side, tr_id):
    parent = FakeParent(FIXTURE["order_accepted"])
    outcome = OrderSendOutcomeTracker()
    result = await OverseasDaytimeClient(parent).place_limit(
        side=side,
        symbol="BRK.B",
        exchange_code="NYSE",
        quantity=1,
        price=Decimal("181.2"),
        pre_send_hook=None,
        outcome=outcome,
    )
    method, url, kwargs = parent.calls[0]
    assert (method, url.endswith(DAYTIME_ORDER_URL)) == ("POST", True)
    assert kwargs["tr_id"] == tr_id
    assert kwargs["headers"]["tr_id"] == tr_id
    assert kwargs["retry_request_errors"] is False
    assert kwargs["max_retries_override"] == 0
    assert kwargs["json_body"] == {
        "CANO": "12345678",
        "ACNT_PRDT_CD": "01",
        "OVRS_EXCG_CD": "NYSE",
        "PDNO": "BRK/B",
        "ORD_QTY": "1",
        "OVRS_ORD_UNPR": "181.20",
        "CTAC_TLNO": "",
        "MGCO_APTM_ODNO": "",
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",
    }
    assert result.status == "accepted"
    assert (result.order_no, result.branch_no) == ("0000004336", "01790")


@pytest.mark.asyncio
async def test_cancel_posts_the_documented_body():
    parent = FakeParent(FIXTURE["cancel_accepted"])
    result = await OverseasDaytimeClient(parent).cancel(
        order_no="0000004336",
        symbol="NVDA",
        exchange_code="NASD",
        quantity=1,
        pre_send_hook=None,
        outcome=OrderSendOutcomeTracker(),
    )
    _, url, kwargs = parent.calls[0]
    assert url.endswith(DAYTIME_CANCEL_URL)
    assert kwargs["tr_id"] == DAYTIME_CANCEL_TR
    assert kwargs["json_body"]["ORGN_ODNO"] == "0000004336"
    assert kwargs["json_body"]["RVSE_CNCL_DVSN_CD"] == "02"
    assert kwargs["json_body"]["OVRS_ORD_UNPR"] == "0"
    assert result.status == "accepted"


def test_business_rejection_in_a_normal_response_proves_no_order():
    outcome = OrderSendOutcomeTracker()
    outcome.mark_dispatched()
    outcome.mark_http_response(200)
    assert classify_send_response(FIXTURE["order_rejected"], outcome).status == (
        "rejected"
    )


def test_rejection_inside_a_5xx_or_ack_without_order_number_is_unknown():
    outcome = OrderSendOutcomeTracker()
    outcome.mark_dispatched()
    outcome.mark_http_response(503)
    assert classify_send_response(FIXTURE["order_rejected"], outcome).status == (
        "unknown"
    )
    no_number = FIXTURE["order_accepted"] | {"output": {"ORD_TMD": "103512"}}
    ok = OrderSendOutcomeTracker()
    ok.mark_dispatched()
    ok.mark_http_response(200)
    assert classify_send_response(no_number, ok).status == "unknown"


@pytest.mark.asyncio
async def test_asking_price_uses_the_day_market_exchange_code():
    parent = FakeParent(FIXTURE["asking_price"])
    book = await OverseasDaytimeClient(parent).asking_price(
        symbol="NVDA", exchange_code="NASD"
    )
    method, url, kwargs = parent.calls[0]
    assert (method, url.endswith(ASKING_PRICE_URL)) == ("GET", True)
    assert kwargs["tr_id"] == ASKING_PRICE_TR
    assert kwargs["params"] == {"AUTH": "", "EXCD": "BAQ", "SYMB": "NVDA"}
    assert (book.bid, book.ask, book.bid_size, book.ask_size) == (
        Decimal("181.1500"),
        Decimal("181.2500"),
        300,
        250,
    )


def test_quote_without_a_top_level_is_refused():
    broken = FIXTURE["asking_price"] | {"output2": {"pbid1": "", "pask1": "1"}}
    with pytest.raises(DaytimeClientError):
        parse_asking_price(broken)


def test_mock_client_is_refused():
    parent = FakeParent({})
    parent._is_mock_client = True
    with pytest.raises(PermissionError):
        OverseasDaytimeClient(parent)


@pytest.mark.asyncio
async def test_unsupported_exchange_is_refused_before_any_request():
    parent = FakeParent(FIXTURE["order_accepted"])
    with pytest.raises(ValueError):
        await OverseasDaytimeClient(parent).place_limit(
            side="buy",
            symbol="NVDA",
            exchange_code="SEHK",
            quantity=1,
            price=Decimal("1"),
            pre_send_hook=None,
            outcome=OrderSendOutcomeTracker(),
        )
    assert parent.calls == []

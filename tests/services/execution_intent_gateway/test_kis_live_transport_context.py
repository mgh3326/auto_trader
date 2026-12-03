"""The KIS hook sees the account and venue actually put in the request."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.brokers.kis import domestic_orders
from app.services.brokers.kis.pre_send import DOMESTIC_SEND_CONTEXT


class Parent:
    _settings = SimpleNamespace(kis_account_no="12345678-90", kis_access_token="fake")
    _hdr_base = {}

    async def _ensure_token(self):
        pass

    def _kis_url(self, path):
        return "https://kis.invalid" + path

    async def _request_with_rate_limit(self, *args, **kwargs):
        body = kwargs["json_body"]
        await kwargs["pre_send_hook"]()
        assert self.seen == (
            body["CANO"],
            body["ACNT_PRDT_CD"],
            body["EXCG_ID_DVSN_CD"],
        )
        return {"rt_cd": "0", "output": {"ODNO": "123", "ORD_TMD": "090000"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("nxt_eligible,route", [(False, "KRX"), (True, "SOR")])
async def test_hook_sees_wire_account_and_route_only_during_hook(
    monkeypatch, cancel, nxt_eligible, route
):
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=nxt_eligible)
    )
    parent = Parent()

    async def hook():
        parent.seen = DOMESTIC_SEND_CONTEXT.get()

    client = domestic_orders.DomesticOrderClient(parent)
    if cancel:
        await client.cancel_korea_order(
            "123",
            "005930",
            1,
            70000,
            "buy",
            krx_fwdg_ord_orgno="1",
            pre_send_hook=hook,
        )
    else:
        await client.order_korea_stock("005930", "buy", 1, 70000, pre_send_hook=hook)
    assert parent.seen == ("12345678", "90", route)
    assert DOMESTIC_SEND_CONTEXT.get() is None


@pytest.mark.asyncio
async def test_context_is_cleared_when_the_hook_refuses():
    async def refuse():
        assert DOMESTIC_SEND_CONTEXT.get() == ("account", "product", "KRX")
        raise ValueError("refused")

    hook = domestic_orders._domestic_send_context(
        refuse, cano="account", product="product", venue="KRX"
    )
    with pytest.raises(ValueError, match="refused"):
        await hook()
    assert DOMESTIC_SEND_CONTEXT.get() is None

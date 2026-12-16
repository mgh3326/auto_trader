"""Tests for KIS domestic orders transient error retry logic."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_NXT_ELIGIBLE_PATH = "app.services.brokers.kis.domestic_orders.is_nxt_eligible"


def _token_error(error_code: str) -> dict[str, str]:
    return {"rt_cd": "1", "msg_cd": error_code, "msg1": "token expired"}


def _make_domestic_orders():
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient

    parent = MagicMock()
    parent._hdr_base = {"content-type": "application/json"}
    parent._ensure_token = AsyncMock()
    parent._kis_url = lambda path: f"https://host{path}"

    token_manager = MagicMock()
    token_manager.clear_token = AsyncMock()
    parent._token_manager = token_manager

    settings = MagicMock()
    settings.kis_account_no = "1234567890"
    settings.kis_access_token = "test-token"
    parent._settings = settings

    return DomesticOrderClient(parent), parent


@pytest.mark.unit
class TestDomesticOrdersTransientRetry:
    """Verify SYDB0050 transient errors trigger retry in domestic daily order."""

    @pytest.fixture
    def _mock_domestic_orders(self):
        """Create DomesticOrderClient with mocked parent."""
        return _make_domestic_orders()

    @pytest.mark.asyncio
    async def test_retries_on_sydb0050_then_succeeds(self, _mock_domestic_orders):
        instance, parent = _mock_domestic_orders

        transient_response = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }
        success_response = {
            "rt_cd": "0",
            "output1": [{"odno": "001", "pdno": "005930"}],
            "ctx_area_fk100": "",
            "ctx_area_nk100": "",
        }

        parent._request_with_rate_limit = AsyncMock(
            side_effect=[transient_response, success_response]
        )

        result = await instance.inquire_daily_order_domestic(
            start_date="20260317", end_date="20260317"
        )

        assert len(result) == 1
        assert result[0]["odno"] == "001"
        assert parent._request_with_rate_limit.call_count == 2

    @pytest.mark.asyncio
    async def test_raises_after_max_retries_exhausted(self, _mock_domestic_orders):
        instance, parent = _mock_domestic_orders

        transient_response = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }

        parent._request_with_rate_limit = AsyncMock(return_value=transient_response)

        with pytest.raises(RuntimeError, match="SYDB0050"):
            await instance.inquire_daily_order_domestic(
                start_date="20260317", end_date="20260317"
            )

    @pytest.mark.asyncio
    async def test_continuation_sydb0050_restarts_from_empty_cursor(
        self, _mock_domestic_orders, monkeypatch
    ):
        instance, parent = _mock_domestic_orders
        monkeypatch.setattr(
            "app.services.brokers.kis.domestic_orders.asyncio.sleep", AsyncMock()
        )
        first_page_before_restart = {
            "rt_cd": "0",
            "output1": [{"odno": "stale", "pdno": "005930"}],
            "ctx_area_fk100": "FK_OLD",
            "ctx_area_nk100": "NK_OLD",
        }
        first_page_after_restart = {
            "rt_cd": "0",
            "output1": [{"odno": "001", "pdno": "005930"}],
            "ctx_area_fk100": "FK_NEW",
            "ctx_area_nk100": "NK_NEW",
        }
        continuation_error = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }
        final_page = {
            "rt_cd": "0",
            "output1": [{"odno": "002", "pdno": "000660"}],
            "ctx_area_fk100": "",
            "ctx_area_nk100": "",
        }
        parent._request_with_rate_limit = AsyncMock(
            side_effect=[
                first_page_before_restart,
                continuation_error,
                first_page_after_restart,
                final_page,
            ]
        )

        result = await instance.inquire_daily_order_domestic(
            start_date="20260317", end_date="20260317", inter_page_delay=0
        )

        assert result == [
            {"odno": "001", "pdno": "005930"},
            {"odno": "002", "pdno": "000660"},
        ]
        assert parent._request_with_rate_limit.call_count == 4
        calls = parent._request_with_rate_limit.call_args_list
        assert calls[0].kwargs["params"]["CTX_AREA_FK100"] == ""
        assert calls[1].kwargs["params"]["CTX_AREA_NK100"] == "NK_OLD"
        assert calls[2].kwargs["params"]["CTX_AREA_FK100"] == ""
        assert calls[2].kwargs["params"]["CTX_AREA_NK100"] == ""
        assert calls[2].kwargs["headers"]["tr_cont"] == ""

    @pytest.mark.asyncio
    async def test_require_complete_continuation_sydb0050_restarts_from_page_one(
        self, _mock_domestic_orders, monkeypatch
    ):
        instance, parent = _mock_domestic_orders
        monkeypatch.setattr(
            "app.services.brokers.kis.domestic_orders.asyncio.sleep", AsyncMock()
        )
        parent._request_with_rate_limit_with_headers = AsyncMock(
            side_effect=[
                (
                    {
                        "rt_cd": "0",
                        "output1": [{"odno": "stale", "pdno": "005930"}],
                        "ctx_area_fk100": "FK_OLD",
                        "ctx_area_nk100": "NK_OLD",
                    },
                    {"tr_cont": "M"},
                ),
                (
                    {
                        "rt_cd": "1",
                        "msg_cd": "SYDB0050",
                        "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
                    },
                    {"tr_cont": "M"},
                ),
                (
                    {
                        "rt_cd": "0",
                        "output1": [{"odno": "001", "pdno": "005930"}],
                        "ctx_area_fk100": "FK_NEW",
                        "ctx_area_nk100": "NK_NEW",
                    },
                    {"tr_cont": "M"},
                ),
                (
                    {
                        "rt_cd": "0",
                        "output1": [{"odno": "002", "pdno": "000660"}],
                        "ctx_area_fk100": "",
                        "ctx_area_nk100": "",
                    },
                    {"tr_cont": "D"},
                ),
            ]
        )

        result = await instance.inquire_daily_order_domestic(
            start_date="20260317",
            end_date="20260317",
            inter_page_delay=0,
            require_complete=True,
        )

        assert result == [
            {"odno": "001", "pdno": "005930"},
            {"odno": "002", "pdno": "000660"},
        ]
        calls = parent._request_with_rate_limit_with_headers.call_args_list
        assert len(calls) == 4
        assert calls[2].kwargs["params"]["CTX_AREA_FK100"] == ""
        assert calls[2].kwargs["params"]["CTX_AREA_NK100"] == ""
        assert calls[2].kwargs["headers"]["tr_cont"] == ""

    @pytest.mark.asyncio
    async def test_repeated_continuation_sydb0050_fails_incomplete(
        self, _mock_domestic_orders, monkeypatch
    ):
        instance, parent = _mock_domestic_orders
        monkeypatch.setattr(
            "app.services.brokers.kis.domestic_orders.asyncio.sleep", AsyncMock()
        )
        responses = []
        for index in range(4):
            responses.extend(
                [
                    {
                        "rt_cd": "0",
                        "output1": [{"odno": f"{index}", "pdno": "005930"}],
                        "ctx_area_fk100": f"FK{index}",
                        "ctx_area_nk100": f"NK{index}",
                    },
                    {
                        "rt_cd": "1",
                        "msg_cd": "SYDB0050",
                        "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
                    },
                ]
            )
        parent._request_with_rate_limit = AsyncMock(side_effect=responses)

        with pytest.raises(RuntimeError, match="incomplete.*SYDB0050"):
            await instance.inquire_daily_order_domestic(
                start_date="20260317", end_date="20260317", inter_page_delay=0
            )

        assert parent._request_with_rate_limit.call_count == 8

    @pytest.mark.asyncio
    async def test_non_retryable_error_raises_immediately(self, _mock_domestic_orders):
        instance, parent = _mock_domestic_orders

        error_response = {
            "rt_cd": "1",
            "msg_cd": "SOME_OTHER",
            "msg1": "알 수 없는 오류",
        }

        parent._request_with_rate_limit = AsyncMock(return_value=error_response)

        with pytest.raises(RuntimeError, match="SOME_OTHER"):
            await instance.inquire_daily_order_domestic(
                start_date="20260317", end_date="20260317"
            )

        assert parent._request_with_rate_limit.call_count == 1

    @pytest.mark.asyncio
    async def test_raises_when_domestic_history_reaches_max_pages_with_cursor(
        self, _mock_domestic_orders
    ):
        instance, parent = _mock_domestic_orders
        parent._request_with_rate_limit = AsyncMock(
            side_effect=[
                {
                    "rt_cd": "0",
                    "output1": [{"ord_no": "001", "pdno": "005930"}],
                    "ctx_area_fk100": "FK2",
                    "ctx_area_nk100": "NK2",
                },
                {
                    "rt_cd": "0",
                    "output1": [{"ord_no": "002", "pdno": "005930"}],
                    "ctx_area_fk100": "FK3",
                    "ctx_area_nk100": "NK3",
                },
            ]
        )

        with pytest.raises(
            RuntimeError, match="domestic daily order history truncated"
        ):
            await instance.inquire_daily_order_domestic(
                start_date="20260201",
                end_date="20260208",
                max_pages=2,
            )


@pytest.mark.unit
class TestDomesticOrdersTokenExpiryMutationGuards:
    """ROB-739: token-expiry mutation resubmits are bounded fail-closed."""

    @pytest.mark.parametrize("error_code", ["EGW00123", "EGW00121"])
    @pytest.mark.asyncio
    async def test_order_token_expiry_repeated_is_bounded_fail_closed(self, error_code):
        instance, parent = _make_domestic_orders()
        parent._request_with_rate_limit = AsyncMock(
            return_value=_token_error(error_code)
        )

        with patch(_NXT_ELIGIBLE_PATH, AsyncMock(return_value=False)):
            with pytest.raises(RuntimeError, match=error_code):
                await instance.order_korea_stock("005930", "buy", 1, 70000)

        assert parent._request_with_rate_limit.call_count == 2
        assert parent._token_manager.clear_token.await_count == 1

    @pytest.mark.parametrize("error_code", ["EGW00123", "EGW00121"])
    @pytest.mark.asyncio
    async def test_cancel_token_expiry_repeated_is_bounded_fail_closed(
        self, error_code
    ):
        instance, parent = _make_domestic_orders()
        parent._request_with_rate_limit = AsyncMock(
            return_value=_token_error(error_code)
        )

        with patch(_NXT_ELIGIBLE_PATH, AsyncMock(return_value=False)):
            with pytest.raises(RuntimeError, match=error_code):
                await instance.cancel_korea_order(
                    order_number="0001",
                    stock_code="005930",
                    quantity=1,
                    price=70000,
                    order_type="buy",
                    krx_fwdg_ord_orgno="00091",
                )

        assert parent._request_with_rate_limit.call_count == 2
        assert parent._token_manager.clear_token.await_count == 1

    @pytest.mark.parametrize("error_code", ["EGW00123", "EGW00121"])
    @pytest.mark.asyncio
    async def test_modify_token_expiry_repeated_is_bounded_fail_closed(
        self, error_code
    ):
        instance, parent = _make_domestic_orders()
        parent._request_with_rate_limit = AsyncMock(
            return_value=_token_error(error_code)
        )

        with patch(_NXT_ELIGIBLE_PATH, AsyncMock(return_value=False)):
            with pytest.raises(RuntimeError, match=error_code):
                await instance.modify_korea_order(
                    order_number="0001",
                    stock_code="005930",
                    quantity=1,
                    new_price=71000,
                    krx_fwdg_ord_orgno="00091",
                )

        assert parent._request_with_rate_limit.call_count == 2
        assert parent._token_manager.clear_token.await_count == 1


@pytest.mark.asyncio
async def test_p2_submit_uses_explicit_nxt_without_token_repost(monkeypatch):
    from app.services.kis_live_p2_dispatch import (
        GATE,
        PilotDispatch,
        account_reference,
        pilot_dispatch,
    )

    instance, parent = _make_domestic_orders()
    monkeypatch.setenv(GATE, "true")
    claim = AsyncMock()
    parent._settings.kis_app_secret = "synthetic"
    from app.services.brokers.kis.account_no import resolve_kis_account_parts

    ref = account_reference(
        parent._settings, resolve_kis_account_parts(parent._settings)
    )

    async def fake_post(*args, **kwargs):
        await kwargs["pre_send_hook"]()
        assert kwargs["json_body"]["EXCG_ID_DVSN_CD"] == "NXT"
        assert kwargs["json_body"]["ORD_DVSN"] == "00"
        assert kwargs["json_body"]["ORD_QTY"] == "1"
        return _token_error("EGW00123")

    parent._request_with_rate_limit = AsyncMock(side_effect=fake_post)
    with patch(_NXT_ELIGIBLE_PATH, new=AsyncMock(return_value=True)):
        with pilot_dispatch(
            PilotDispatch("005930", "buy", 1_500_000, claim, account_ref=ref),
            confirm=True,
        ):
            with pytest.raises(RuntimeError, match="submit rejected or unresolved"):
                await instance.order_korea_stock("005930", "buy", 1, 1_500_000)
    parent._request_with_rate_limit.assert_awaited_once()
    parent._token_manager.clear_token.assert_not_awaited()
    claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_p2_complete_history_refuses_repeated_continuation_cursor():
    instance, parent = _make_domestic_orders()
    row = {"odno": "0000000001"}
    page = {
        "rt_cd": "0",
        "output1": [row],
        "ctx_area_fk100": "",
        "ctx_area_nk100": "tail",
    }
    parent._request_with_rate_limit_with_headers = AsyncMock(
        return_value=(page, {"tr_cont": "M"})
    )
    with pytest.raises(RuntimeError, match="invalid cursor"):
        await instance.inquire_daily_order_domestic(
            "20261201", "20261201", inter_page_delay=0, require_complete=True
        )
    assert parent._request_with_rate_limit_with_headers.await_count == 2


@pytest.mark.asyncio
async def test_p2_complete_history_uses_terminal_header_even_with_cursor():
    instance, parent = _make_domestic_orders()
    row = {"odno": "0000000001"}
    page = {
        "rt_cd": "0",
        "output1": [row],
        "ctx_area_fk100": "",
        "ctx_area_nk100": "tail",
    }
    parent._request_with_rate_limit_with_headers = AsyncMock(
        return_value=(page, {"tr_cont": "D"})
    )
    assert await instance.inquire_daily_order_domestic(
        "20261201", "20261201", require_complete=True
    ) == [row]
    parent._request_with_rate_limit_with_headers.assert_awaited_once()


@pytest.mark.asyncio
async def test_p2_cancel_uses_bound_original_order_and_does_not_repost(monkeypatch):
    from app.services.kis_live_p2_dispatch import (
        GATE,
        PilotDispatch,
        account_reference,
        pilot_dispatch,
    )

    instance, parent = _make_domestic_orders()
    monkeypatch.setenv(GATE, "true")
    claim = AsyncMock()
    parent._settings.kis_app_secret = "synthetic"
    from app.services.brokers.kis.account_no import resolve_kis_account_parts

    ref = account_reference(
        parent._settings, resolve_kis_account_parts(parent._settings)
    )

    async def fake_post(*args, **kwargs):
        await kwargs["pre_send_hook"]()
        body = kwargs["json_body"]
        assert body["EXCG_ID_DVSN_CD"] == "NXT"
        assert body["ORGN_ODNO"] == "0000000001"
        assert body["KRX_FWDG_ORD_ORGNO"] == "99999"
        assert body["RVSE_CNCL_DVSN_CD"] == "02"
        assert body["QTY_ALL_ORD_YN"] == "Y"
        return _token_error("EGW00123")

    parent._request_with_rate_limit = AsyncMock(side_effect=fake_post)
    dispatch = PilotDispatch(
        "005930", "buy", 1_500_000, claim, "0000000001", "99999", ref
    )
    with pilot_dispatch(dispatch, confirm=True):
        with pytest.raises(RuntimeError, match="cancel rejected or unresolved"):
            await instance.cancel_korea_order(
                "0000000001",
                "005930",
                1,
                1_500_000,
                "buy",
                krx_fwdg_ord_orgno="99999",
            )
    parent._request_with_rate_limit.assert_awaited_once()
    parent._token_manager.clear_token.assert_not_awaited()
    claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_p2_transport_refuses_another_account_before_post(monkeypatch):
    from app.services.kis_live_p2_dispatch import GATE, PilotDispatch, pilot_dispatch

    instance, parent = _make_domestic_orders()
    monkeypatch.setenv(GATE, "true")
    parent._settings.kis_app_secret = "synthetic"
    parent._request_with_rate_limit = AsyncMock()
    claim = AsyncMock()
    dispatch = PilotDispatch("005930", "buy", 70000, claim, account_ref="b" * 64)
    with pilot_dispatch(dispatch, confirm=True):
        with pytest.raises(PermissionError, match="does not match the authorized leg"):
            await instance.order_korea_stock("005930", "buy", 1, 70000)
    parent._request_with_rate_limit.assert_not_awaited()
    claim.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_daily_order_read_reports_the_response_code_on_request():
    instance, parent = _make_domestic_orders()
    parent._request_with_rate_limit = AsyncMock(
        return_value={
            "rt_cd": "0",
            "msg_cd": "70070000",
            "output1": [],
            "ctx_area_fk100": "",
            "ctx_area_nk100": "",
        }
    )
    meta: dict = {}

    rows = await instance.inquire_daily_order_domestic(
        start_date="20261207", end_date="20261207", response_meta=meta
    )

    assert rows == []
    assert meta == {"msg_cd": "70070000"}

"""Tests for KIS overseas orders transient error retry logic."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.unit
class TestOverseasOrdersTransientRetry:
    """Verify SYDB0050 transient errors trigger retry in overseas daily order."""

    @pytest.fixture
    def _mock_overseas_orders(self):
        """Create OverseasOrders instance with mocked parent."""
        from app.services.brokers.kis.overseas_orders import OverseasOrderClient

        parent = MagicMock()
        parent._hdr_base = {"content-type": "application/json"}
        parent._ensure_token = AsyncMock()
        token_manager = MagicMock()
        token_manager.clear_token = AsyncMock()
        parent._token_manager = token_manager
        parent._kis_url = lambda path: f"https://host{path}"

        settings = MagicMock()
        settings.kis_account_no = "1234567890"
        settings.kis_access_token = "test-token"
        parent._settings = settings

        instance = OverseasOrderClient(parent)
        return instance, parent

    @pytest.mark.asyncio
    async def test_retries_on_sydb0050_then_succeeds(self, _mock_overseas_orders):
        instance, parent = _mock_overseas_orders

        transient_response = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }
        success_response = {
            "rt_cd": "0",
            "output1": [{"odno": "001", "pdno": "AAPL"}],
            "ctx_area_fk200": "",
            "ctx_area_nk200": "",
        }

        parent._request_with_rate_limit = AsyncMock(
            side_effect=[transient_response, success_response]
        )

        result = await instance.inquire_daily_order_overseas(
            start_date="20260317", end_date="20260317"
        )

        assert len(result) == 1
        assert result[0]["odno"] == "001"
        assert parent._request_with_rate_limit.call_count == 2

    @pytest.mark.asyncio
    async def test_raises_after_max_retries_exhausted(self, _mock_overseas_orders):
        instance, parent = _mock_overseas_orders

        transient_response = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }

        parent._request_with_rate_limit = AsyncMock(return_value=transient_response)

        with pytest.raises(RuntimeError, match="SYDB0050"):
            await instance.inquire_daily_order_overseas(
                start_date="20260317", end_date="20260317"
            )

    @pytest.mark.asyncio
    async def test_continuation_sydb0050_restarts_from_empty_cursor(
        self, _mock_overseas_orders, monkeypatch
    ):
        instance, parent = _mock_overseas_orders
        monkeypatch.setattr(
            "app.services.brokers.kis.overseas_orders.asyncio.sleep", AsyncMock()
        )
        first_page_before_restart = {
            "rt_cd": "0",
            "output1": [{"odno": "stale", "pdno": "AAPL"}],
            "ctx_area_fk200": "FK_OLD",
            "ctx_area_nk200": "NK_OLD",
        }
        first_page_after_restart = {
            "rt_cd": "0",
            "output1": [{"odno": "001", "pdno": "AAPL"}],
            "ctx_area_fk200": "FK_NEW",
            "ctx_area_nk200": "NK_NEW",
        }
        continuation_error = {
            "rt_cd": "1",
            "msg_cd": "SYDB0050",
            "msg1": "조회이후에 자료가 변경되었습니다.(다시 조회하세요)",
        }
        final_page = {
            "rt_cd": "0",
            "output1": [{"odno": "002", "pdno": "MSFT"}],
            "ctx_area_fk200": "",
            "ctx_area_nk200": "",
        }
        parent._request_with_rate_limit = AsyncMock(
            side_effect=[
                first_page_before_restart,
                continuation_error,
                first_page_after_restart,
                final_page,
            ]
        )

        result = await instance.inquire_daily_order_overseas(
            start_date="20260317", end_date="20260317", inter_page_delay=0
        )

        assert result == [
            {"odno": "001", "pdno": "AAPL"},
            {"odno": "002", "pdno": "MSFT"},
        ]
        assert parent._request_with_rate_limit.call_count == 4
        calls = parent._request_with_rate_limit.call_args_list
        assert calls[0].kwargs["params"]["CTX_AREA_FK200"] == ""
        assert calls[1].kwargs["params"]["CTX_AREA_NK200"] == "NK_OLD"
        assert calls[2].kwargs["params"]["CTX_AREA_FK200"] == ""
        assert calls[2].kwargs["params"]["CTX_AREA_NK200"] == ""
        assert calls[2].kwargs["headers"]["tr_cont"] == ""

    @pytest.mark.asyncio
    async def test_repeated_continuation_sydb0050_fails_incomplete(
        self, _mock_overseas_orders, monkeypatch
    ):
        instance, parent = _mock_overseas_orders
        monkeypatch.setattr(
            "app.services.brokers.kis.overseas_orders.asyncio.sleep", AsyncMock()
        )
        responses = []
        for index in range(4):
            responses.extend(
                [
                    {
                        "rt_cd": "0",
                        "output1": [{"odno": f"{index}", "pdno": "AAPL"}],
                        "ctx_area_fk200": f"FK{index}",
                        "ctx_area_nk200": f"NK{index}",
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
            await instance.inquire_daily_order_overseas(
                start_date="20260317", end_date="20260317", inter_page_delay=0
            )

        assert parent._request_with_rate_limit.call_count == 8

    @pytest.mark.asyncio
    async def test_non_retryable_error_raises_immediately(self, _mock_overseas_orders):
        instance, parent = _mock_overseas_orders

        error_response = {
            "rt_cd": "1",
            "msg_cd": "SOME_OTHER",
            "msg1": "알 수 없는 오류",
        }
        parent._request_with_rate_limit = AsyncMock(return_value=error_response)

        with pytest.raises(RuntimeError, match="SOME_OTHER"):
            await instance.inquire_daily_order_overseas(
                start_date="20260317", end_date="20260317"
            )

        # Should fail on first attempt, no retry
        assert parent._request_with_rate_limit.call_count == 1

    @pytest.fixture
    def _successful_order_response(self):
        return {
            "rt_cd": "0",
            "msg1": "주문 전송 완료",
            "output": {"ODNO": "0000000001", "ORD_TMD": "093000"},
        }

    @pytest.mark.asyncio
    async def test_mock_us_sell_order_uses_portal_tr_id(
        self, _mock_overseas_orders, _successful_order_response
    ):
        """KIS API Portal lists VTTT1001U as US mock sell, not VTTT1006U."""
        instance, parent = _mock_overseas_orders
        parent._kis_url = MagicMock(return_value="https://openapivts.example/order")
        parent._request_with_rate_limit = AsyncMock(
            return_value=_successful_order_response
        )

        await instance.sell_overseas_stock(
            symbol="F",
            exchange_code="NYSE",
            quantity=1,
            price=18.0,
            is_mock=True,
        )

        _, kwargs = parent._request_with_rate_limit.call_args
        assert kwargs["tr_id"] == "VTTT1001U"
        assert kwargs["headers"]["tr_id"] == "VTTT1001U"
        assert kwargs["json_body"]["SLL_TYPE"] == "00"
        assert kwargs["json_body"]["ORD_DVSN"] == "00"

    @pytest.mark.asyncio
    async def test_non_us_mock_sell_order_keeps_generic_tr_id_until_verified(
        self, _mock_overseas_orders, _successful_order_response
    ):
        instance, parent = _mock_overseas_orders
        parent._kis_url = MagicMock(return_value="https://openapivts.example/order")
        parent._request_with_rate_limit = AsyncMock(
            return_value=_successful_order_response
        )

        await instance.sell_overseas_stock(
            symbol="0700",
            exchange_code="SEHK",
            quantity=1,
            price=300.0,
            is_mock=True,
        )

        _, kwargs = parent._request_with_rate_limit.call_args
        assert kwargs["tr_id"] == "VTTT1006U"
        assert kwargs["headers"]["tr_id"] == "VTTT1006U"

    @pytest.mark.asyncio
    async def test_raises_when_overseas_history_reaches_max_pages_with_cursor(
        self, _mock_overseas_orders
    ):
        instance, parent = _mock_overseas_orders
        parent._request_with_rate_limit = AsyncMock(
            side_effect=[
                {
                    "rt_cd": "0",
                    "output1": [{"odno": "001", "pdno": "AAPL"}],
                    "ctx_area_fk200": "FK2",
                    "ctx_area_nk200": "NK2",
                },
                {
                    "rt_cd": "0",
                    "output1": [{"odno": "002", "pdno": "AAPL"}],
                    "ctx_area_fk200": "FK3",
                    "ctx_area_nk200": "NK3",
                },
            ]
        )

        with pytest.raises(
            RuntimeError, match="overseas daily order history truncated"
        ):
            await instance.inquire_daily_order_overseas(
                start_date="20260201",
                end_date="20260208",
                max_pages=2,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_code", ["EGW00123", "EGW00121"])
    async def test_pending_inquiry_token_expiry_repeated_is_bounded(
        self, _mock_overseas_orders, error_code
    ):
        instance, parent = _mock_overseas_orders
        parent._request_with_rate_limit = AsyncMock(
            return_value={
                "rt_cd": "1",
                "msg_cd": error_code,
                "msg1": "token expired",
            }
        )

        with pytest.raises(RuntimeError, match=error_code):
            await instance.inquire_overseas_orders("NASD")

        assert parent._request_with_rate_limit.call_count == 2
        assert parent._token_manager.clear_token.await_count == 1
        assert parent._ensure_token.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_code", ["EGW00123", "EGW00121"])
    async def test_daily_inquiry_token_expiry_repeated_is_bounded(
        self, _mock_overseas_orders, error_code
    ):
        instance, parent = _mock_overseas_orders
        parent._request_with_rate_limit = AsyncMock(
            return_value={
                "rt_cd": "1",
                "msg_cd": error_code,
                "msg1": "token expired",
            }
        )

        with pytest.raises(RuntimeError, match=error_code):
            await instance.inquire_daily_order_overseas(
                start_date="20260317", end_date="20260317"
            )

        assert parent._request_with_rate_limit.call_count == 2
        assert parent._token_manager.clear_token.await_count == 1
        assert parent._ensure_token.await_count == 2

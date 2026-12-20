"""KIS adapter: protected-quantity lease, order evidence matching, ledger write."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.brokers.kis.overseas_daytime import DaytimeSendResult
from app.services.kis_us_daymarket_pilot import broker as broker_mod
from app.services.kis_us_daymarket_pilot.broker import KisDaymarketBroker
from app.services.kis_us_daymarket_pilot.session import KST

from .fakes import FIXTURE

NOW = datetime(2026, 11, 30, 11, 0, tzinfo=KST)


class FakeClient:
    _is_mock_client = False

    def __init__(self, rows=None, error=None):
        self._settings = SimpleNamespace(
            kis_access_token="t",
            kis_account_no="12345678-01",
            kis_app_secret="secret",
        )
        self._hdr_base = {}
        self.rows = rows or []
        self.error = error
        self.posts = []
        self.margin = []

    async def _ensure_token(self):
        return None

    def _kis_url(self, path):
        return path

    async def _request_with_rate_limit(self, method, url, **kwargs):
        await kwargs["pre_send_hook"]()
        self.posts.append(kwargs.get("json_body"))
        kwargs["send_outcome"].mark_dispatched()
        kwargs["send_outcome"].mark_http_response(200)
        return FIXTURE["order_accepted"]

    async def inquire_overseas_margin(self, is_mock=False):
        assert is_mock is False
        return self.margin

    async def inquire_daily_order_overseas(self, **kwargs):
        if self.error:
            raise self.error
        return self.rows


class Lease:
    active = True

    def __init__(self, allowed, release_error=None):
        self.allowed = allowed
        self.released = False
        self.release_error = release_error

    async def evaluate(self, **kwargs):
        self.evaluated = kwargs
        return SimpleNamespace(allowed=self.allowed)

    async def release(self):
        self.released = True
        if self.release_error is not None:
            raise self.release_error


@pytest.fixture
def lease(monkeypatch):
    holder = {}

    async def prepare(**kwargs):
        holder["lease"] = Lease(
            holder.get("allowed", True), holder.get("release_error")
        )
        return holder["lease"]

    async def holdings(symbol):
        return {"broker_sellable_quantity": 1, "total_quantity": 1}

    import app.services.protected_quantity_service as pq

    monkeypatch.setattr(pq, "prepare_live_sell_lease", prepare)
    monkeypatch.setattr(broker_mod, "_holdings", holdings)
    return holder


async def _noop():
    return None


@pytest.mark.asyncio
async def test_protected_floor_refuses_the_sell_before_any_post(lease):
    lease["allowed"] = False
    client = FakeClient()
    attempt = await KisDaymarketBroker(client).submit(
        side="sell",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.25"),
        quantity=8,
        before_send=_noop,
    )
    assert (attempt.status, attempt.error_type) == (
        "rejected",
        "ProtectedQuantityFloor",
    )
    assert client.posts == []
    assert lease["lease"].released


@pytest.mark.asyncio
async def test_allowed_sell_posts_once_and_releases_the_lease(lease):
    client = FakeClient()
    attempt = await KisDaymarketBroker(client).submit(
        side="sell",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.25"),
        quantity=8,
        before_send=_noop,
    )
    assert attempt.status == "accepted"
    assert len(client.posts) == 1
    assert lease["lease"].released


@pytest.mark.asyncio
async def test_failing_pre_send_hook_propagates_without_posting():
    async def refuse():
        raise PermissionError("window closed")

    client = FakeClient()
    with pytest.raises(PermissionError, match="window closed"):
        await KisDaymarketBroker(client).submit(
            side="buy",
            symbol="NVDA",
            exchange="NASD",
            price=Decimal("181.15"),
            quantity=8,
            before_send=refuse,
        )
    assert client.posts == []


@pytest.mark.asyncio
async def test_transport_failure_after_hook_is_an_unknown_send():
    class DisconnectedClient(FakeClient):
        async def _request_with_rate_limit(self, method, url, **kwargs):
            await kwargs["pre_send_hook"]()
            kwargs["send_outcome"].mark_dispatched()
            raise TimeoutError

    attempt = await KisDaymarketBroker(DisconnectedClient()).submit(
        side="buy",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.15"),
        quantity=8,
        before_send=_noop,
    )
    assert (attempt.status, attempt.error_type) == ("unknown", "TimeoutError")


@pytest.mark.asyncio
async def test_order_state_matches_one_row_by_order_number_and_symbol():
    duplicate = FIXTURE["ccnl_row_filled_buy"] | {
        "odno": "0000000579",
        "ft_ord_unpr3": "151.30",
        "ft_ccld_unpr3": "151.30",
    }
    rows = [
        duplicate,
        duplicate.copy(),
        FIXTURE["ccnl_row_filled_buy"] | {"odno": "0000009999"},
        FIXTURE["ccnl_row_filled_buy"] | {"pdno": "AAPL", "odno": "5555"},
    ]
    state = await KisDaymarketBroker(FakeClient(rows)).order_state(
        order_no="0000000579",
        symbol="NVDA",
        claimed_at=NOW,
        side="buy",
        quantity=1,
        price=Decimal("151.30"),
    )
    assert (state.status, state.filled_qty, state.fill_price) == (
        "filled",
        1,
        Decimal("151.30000000"),
    )
    missing = await KisDaymarketBroker(FakeClient([])).order_state(
        order_no="4336",
        symbol="NVDA",
        claimed_at=NOW,
        side="buy",
        quantity=1,
        price=Decimal("181.15"),
    )
    assert missing is None


@pytest.mark.asyncio
async def test_order_state_read_failure_is_not_absence():
    with pytest.raises(RuntimeError):
        await KisDaymarketBroker(FakeClient(error=RuntimeError("x"))).order_state(
            order_no="4336",
            symbol="NVDA",
            claimed_at=NOW,
            side="buy",
            quantity=1,
            price=Decimal("181.15"),
        )
    duplicate = [
        FIXTURE["ccnl_row_filled_buy"],
        FIXTURE["ccnl_row_filled_buy"] | {"ft_ccld_unpr3": "999.99"},
    ]
    with pytest.raises(RuntimeError, match="more than one"):
        await KisDaymarketBroker(FakeClient(duplicate)).order_state(
            order_no="4336",
            symbol="NVDA",
            claimed_at=NOW,
            side="buy",
            quantity=1,
            price=Decimal("181.15"),
        )


@pytest.mark.asyncio
async def test_ledger_write_goes_through_the_service_writer(monkeypatch):
    import app.mcp_server.tooling.live_order_ledger as ledger

    captured = {}

    async def save(**kwargs):
        captured.update(kwargs)
        return 7

    monkeypatch.setattr(ledger, "_save_live_order_ledger", save)
    ledger_id = await KisDaymarketBroker(FakeClient()).record_ledger(
        signal_id="p6-20261130-NVDA-buy-01",
        side="buy",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.15"),
        quantity=8,
        result=DaytimeSendResult("accepted", order_no="0000004336"),
    )
    assert ledger_id == 7
    assert captured["broker"] == "kis"
    assert captured["account_scope"] == "kis_live"
    assert captured["market"] == "us"
    assert captured["status"] == "accepted"
    assert captured["order_no"] == "0000004336"
    assert captured["quantity"] == 8
    assert captured["amount"] == pytest.approx(8 * 181.15)
    assert captured["idempotency_key"] == "p6-20261130-NVDA-buy-01"
    assert captured["strategy"] == "kis_us_daymarket_pilot_p6"


def test_mock_client_is_refused():
    client = FakeClient()
    client._is_mock_client = True
    with pytest.raises(PermissionError):
        KisDaymarketBroker(client)


def test_account_reference_is_a_keyed_digest():
    ref = KisDaymarketBroker(FakeClient()).account_reference()
    assert len(ref) == 64 and "12345678" not in ref


def _normalized_margin_row(**overrides):
    # Shape returned by AccountClient.inquire_overseas_margin (account.py:783).
    row = {
        "natn_name": "미국",
        "crcy_cd": "USD",
        "frcr_dncl_amt1": 1500.0,
        "frcr_ord_psbl_amt1": 0.0,
        "frcr_gnrl_ord_psbl_amt": 1234.5,
        "itgr_ord_psbl_amt": 0.0,
        "frcr_buy_amt_smtl": 0.0,
        "tot_evlu_pfls_amt": 0.0,
        "ovrs_tot_pfls": 0.0,
    }
    return row | overrides


@pytest.mark.asyncio
async def test_usd_orderable_reads_the_normalized_general_amount():
    """Finding 1: the normalized margin rows carry frcr_gnrl_ord_psbl_amt."""
    client = FakeClient()
    client.margin = [
        _normalized_margin_row(natn_name="홍콩", crcy_cd="HKD"),
        _normalized_margin_row(),
    ]
    assert await KisDaymarketBroker(client).usd_orderable() == Decimal("1234.5")


@pytest.mark.asyncio
async def test_usd_orderable_zero_or_ambiguous_is_unknown():
    client = FakeClient()
    client.margin = [_normalized_margin_row(frcr_gnrl_ord_psbl_amt=0.0)]
    assert await KisDaymarketBroker(client).usd_orderable() is None
    client.margin = [_normalized_margin_row(), _normalized_margin_row()]
    assert await KisDaymarketBroker(client).usd_orderable() is None


@pytest.mark.asyncio
async def test_verified_lease_cleanup_error_keeps_the_accepted_sell(lease):
    """Finding 4: a verified post-send cleanup error must not lose the ACK."""
    from app.services.protected_quantity_service import (
        VerifiedLiveSellLeaseCleanupError,
    )

    lease["release_error"] = VerifiedLiveSellLeaseCleanupError(
        RuntimeError("close"), close_completed=True
    )
    client = FakeClient()
    attempt = await KisDaymarketBroker(client).submit(
        side="sell",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.25"),
        quantity=8,
        before_send=_noop,
    )
    assert attempt.status == "accepted"
    assert attempt.result.order_no == "0000004336"
    assert lease["lease"].released


@pytest.mark.asyncio
async def test_held_quantity_reads_total_and_zero_when_absent(monkeypatch):
    async def none(symbol):
        return None

    async def three(symbol):
        return {"total_quantity": 3.0}

    monkeypatch.setattr(broker_mod, "_holdings", none)
    assert await KisDaymarketBroker(FakeClient()).held_quantity("NVDA") == 0
    monkeypatch.setattr(broker_mod, "_holdings", three)
    assert await KisDaymarketBroker(FakeClient()).held_quantity("NVDA") == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ({}, "expired"),
        ({"rjct_rson": "1234"}, "rejected"),
        ({"rjct_rson_name": "주문가능수량 초과"}, "rejected"),
        ({"rjct_rson": "0000"}, "expired"),
    ],
)
async def test_complete_history_resolves_expiry_and_explicit_rejection(reason, status):
    row = FIXTURE["ccnl_row_open_buy"] | {"nccs_qty": "0"} | reason
    state = await KisDaymarketBroker(FakeClient([row])).order_state(
        order_no="4336",
        symbol="NVDA",
        claimed_at=NOW,
        side="buy",
        quantity=1,
        price=Decimal("181.15"),
    )
    assert state is not None and state.status == status


@pytest.mark.asyncio
async def test_order_state_matches_legacy_claim_at_wire_price():
    state = await KisDaymarketBroker(
        FakeClient([FIXTURE["ccnl_row_filled_buy"]])
    ).order_state(
        order_no="4336",
        symbol="NVDA",
        claimed_at=NOW,
        side="buy",
        quantity=1,
        price=Decimal("181.154"),
    )
    assert state is not None and state.status == "filled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {},
        pytest.param({"ord_gno_brno": "02111"}, id="different-numbering-branch"),
        {"odno": "0000004444"},
        {"pdno": "AAPL"},
        {"ord_dt": "20261129"},
        {"sll_buy_dvsn_cd": "01"},
        {"ft_ord_qty": "1.5"},
        {"ft_ord_unpr3": "151.31"},
        {"ft_ccld_qty": "1.5"},
        {"ft_ccld_unpr3": "151.31"},
        {"ft_ccld_unpr3": ""},
        {"nccs_qty": ""},
        {"nccs_qty": "1"},
        {"ft_ccld_qty": "0", "ft_ccld_unpr3": "0", "nccs_qty": "1"},
        {"ft_ccld_qty": "0", "ft_ccld_unpr3": "0", "prcs_stat_name": ""},
        {"ft_ccld_qty": "0", "ft_ccld_unpr3": "0", "prcs_stat_name": "접수"},
    ],
)
@pytest.mark.parametrize(
    "branch_no", ["01790", None], ids=["known-branch", "missing-branch"]
)
async def test_order_state_recovers_exact_terminal_row_on_continuation_error(
    monkeypatch, overrides, branch_no
):
    from unittest.mock import AsyncMock

    from app.services.brokers.kis.client import KISClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    client = FakeClient()
    client._overseas_orders = OverseasOrderClient(client)
    monkeypatch.setattr(
        FakeClient,
        "inquire_daily_order_overseas",
        KISClient.inquire_daily_order_overseas,
    )
    page_one = {
        "rt_cd": "0",
        "output": [
            FIXTURE["ccnl_row_filled_buy"]
            | {"ft_ord_unpr3": "151.30", "ft_ccld_unpr3": "151.30"}
            | overrides
        ]
        * (2 if not overrides else 1),
        "ctx_area_fk200": "FK",
        "ctx_area_nk200": "NK",
    }
    continuation_error = {"rt_cd": "1", "msg_cd": "SYDB0050"}
    monkeypatch.setattr(
        "app.services.brokers.kis.overseas_orders.asyncio.sleep", AsyncMock()
    )
    request = AsyncMock(side_effect=[page_one, continuation_error] * 4)
    monkeypatch.setattr(client, "_request_with_rate_limit", request)

    async def read_order():
        return await KisDaymarketBroker(client).order_state(
            order_no="4336",
            symbol="NVDA",
            branch_no=branch_no,
            claimed_at=NOW,
            side="buy",
            quantity=1,
            price=Decimal("151.30"),
        )

    if overrides or branch_no is None:
        with pytest.raises(RuntimeError, match="full inquiry restarts exhausted"):
            await read_order()
        assert request.await_count == 8
    else:
        state = await read_order()
        assert state.status == "filled"
        assert state.fill_price == Decimal("151.30")
        assert request.await_count == 2
    first, second = request.await_args_list[:2]
    assert first.args[0] == second.args[0] == "GET"
    params = first.kwargs["params"]
    assert params["PDNO"] == "NVDA"
    assert params["ORD_STRT_DT"] == params["ORD_END_DT"] == "20261130"
    assert params["OVRS_EXCG_CD"] == "NASD"
    assert params["ODNO"] == ""
    assert second.kwargs["headers"]["tr_cont"] == "N"
    assert second.kwargs["params"]["CTX_AREA_NK200"] == "NK"


@pytest.mark.asyncio
async def test_submit_and_cancel_carry_the_whole_share_quantity(lease):
    """hk 8217: the POST bodies and the protected floor see the real quantity."""
    client = FakeClient()
    broker = KisDaymarketBroker(client)
    attempt = await broker.submit(
        side="sell",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.25"),
        quantity=8,
        before_send=_noop,
    )
    assert attempt.status == "accepted"
    assert lease["lease"].evaluated["quantity"] == 8
    assert client.posts[0]["ORD_QTY"] == "8"
    await broker.cancel(
        order_no="0000004336",
        symbol="NVDA",
        exchange="NASD",
        quantity=8,
        before_send=_noop,
    )
    assert client.posts[1]["ORD_QTY"] == "8"


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity", [0, -1, 1.0, True])
async def test_submit_refuses_a_non_positive_or_fractional_quantity(lease, quantity):
    client = FakeClient()
    with pytest.raises(ValueError, match="positive whole share"):
        await KisDaymarketBroker(client).submit(
            side="buy",
            symbol="NVDA",
            exchange="NASD",
            price=Decimal("181.15"),
            quantity=quantity,
            before_send=_noop,
        )
    assert client.posts == []


@pytest.mark.asyncio
async def test_partial_fill_with_no_remainder_is_terminal_alert_evidence():
    row = FIXTURE["ccnl_row_open_buy"] | {
        "ft_ord_qty": "8",
        "ft_ord_unpr3": "181.15000000",
        "ft_ccld_qty": "3",
        "nccs_qty": "0",
        # Stale accepted status must not hide numeric no-remainder evidence.
        "prcs_stat_name": "접수",
    }
    state = await KisDaymarketBroker(FakeClient([row])).order_state(
        order_no="4336",
        symbol="NVDA",
        claimed_at=NOW,
        side="buy",
        quantity=8,
        price=Decimal("181.15"),
    )
    assert state is not None
    assert (state.status, state.filled_qty, state.remaining_qty, state.fill_price) == (
        "partial_fill",
        3,
        0,
        None,
    )

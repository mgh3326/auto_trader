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
        self.posts.append(kwargs.get("json_body"))
        await kwargs["pre_send_hook"]()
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
        before_send=_noop,
    )
    assert attempt.status == "accepted"
    assert len(client.posts) == 1
    assert lease["lease"].released


@pytest.mark.asyncio
async def test_failing_pre_send_hook_is_a_proven_unsent_rejection(lease):
    async def refuse():
        raise PermissionError("window closed")

    client = FakeClient()
    attempt = await KisDaymarketBroker(client).submit(
        side="buy",
        symbol="NVDA",
        exchange="NASD",
        price=Decimal("181.15"),
        before_send=refuse,
    )
    assert (attempt.status, attempt.error_type) == ("rejected", "PermissionError")


@pytest.mark.asyncio
async def test_order_state_matches_one_row_by_order_number_and_symbol():
    rows = [
        FIXTURE["ccnl_row_filled_buy"],
        FIXTURE["ccnl_row_filled_buy"] | {"odno": "0000009999"},
        FIXTURE["ccnl_row_filled_buy"] | {"pdno": "AAPL", "odno": "4336"},
    ]
    state = await KisDaymarketBroker(FakeClient(rows)).order_state(
        order_no="4336", symbol="NVDA", exchange="NASD", claimed_at=NOW
    )
    assert (state.status, state.filled_qty, state.fill_price) == (
        "filled",
        1,
        Decimal("181.15000000"),
    )
    missing = await KisDaymarketBroker(FakeClient([])).order_state(
        order_no="4336", symbol="NVDA", exchange="NASD", claimed_at=NOW
    )
    assert missing is None


@pytest.mark.asyncio
async def test_order_state_read_failure_is_not_absence():
    with pytest.raises(RuntimeError):
        await KisDaymarketBroker(FakeClient(error=RuntimeError("x"))).order_state(
            order_no="4336", symbol="NVDA", exchange="NASD", claimed_at=NOW
        )
    duplicate = [FIXTURE["ccnl_row_filled_buy"]] * 2
    with pytest.raises(RuntimeError, match="more than one"):
        await KisDaymarketBroker(FakeClient(duplicate)).order_state(
            order_no="4336", symbol="NVDA", exchange="NASD", claimed_at=NOW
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
        result=DaytimeSendResult("accepted", order_no="0000004336"),
    )
    assert ledger_id == 7
    assert captured["broker"] == "kis"
    assert captured["account_scope"] == "kis_live"
    assert captured["market"] == "us"
    assert captured["status"] == "accepted"
    assert captured["order_no"] == "0000004336"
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

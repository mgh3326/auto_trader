"""hk 8026 — KIS US reconcile read survives continuation SYDB0050 by narrowing.

Incident: from 2026-12-02 05:45 KST every ``--broker kis --markets us`` run failed
with "full inquiry restarts exhausted at page=2 ... SYDB0050". The fake broker
below answers SYDB0050 on *every* continuation page; only queries whose result
fits one page succeed. The fetcher must then partition the window (KST day, then
sell/buy side), read every row exactly once, and fail closed — returning no rows
— when a partition still cannot be read completely.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.timezone import KST

PAGE_SIZE = 2


def _row(odno: str, ord_dt: str, side: str, tmd: str = "100000") -> dict:
    return {
        "odno": odno,
        "pdno": "SMH",
        "sll_buy_dvsn_cd": side,
        "ft_ccld_qty": "1",
        "ft_ccld_unpr3": "250.00",
        "ft_ccld_amt3": "250.00",
        "ord_dt": ord_dt,
        "ord_tmd": tmd,
    }


class FakeKisBroker:
    """Fake HTTP layer of the overseas daily-order TR (page 2 is always SYDB0050)."""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.queries: list[tuple[str, str, str]] = []  # distinct, in first-seen order

    async def request(self, method, url, **kwargs):
        params = kwargs["params"]
        start, end, side = (
            params["ORD_STRT_DT"],
            params["ORD_END_DT"],
            params["SLL_BUY_DVSN"],
        )
        if params["CTX_AREA_NK200"]:  # any continuation page
            return {"rt_cd": "1", "msg_cd": "SYDB0050", "msg1": "retry"}
        # the client restarts a failing full inquiry 3x; record each query once
        if (start, end, side) not in self.queries:
            self.queries.append((start, end, side))
        matching = [
            r
            for r in self.rows
            if start <= r["ord_dt"] <= end and side in ("00", r["sll_buy_dvsn_cd"])
        ]
        has_more = len(matching) > PAGE_SIZE
        return {
            "rt_cd": "0",
            "output1": matching[:PAGE_SIZE],
            "ctx_area_fk200": "FK" if has_more else "",
            "ctx_area_nk200": "NK" if has_more else "",
        }


def _install(monkeypatch, rows: list[dict]):
    from app.services import filled_orders_service as svc
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    broker = FakeKisBroker(rows)
    parent = MagicMock()
    parent._hdr_base = {}
    parent._ensure_token = AsyncMock()
    parent._token_manager = MagicMock(clear_token=AsyncMock())
    parent._kis_url = lambda path: f"https://host{path}"
    parent._settings = MagicMock(kis_account_no="1234567890", kis_access_token="t")
    parent._request_with_rate_limit = broker.request
    client = OverseasOrderClient(parent)

    fake_kis = MagicMock()
    fake_kis.inquire_daily_order_overseas = client.inquire_daily_order_overseas
    monkeypatch.setattr(svc, "KISClient", lambda: fake_kis)
    monkeypatch.setattr(
        "app.services.brokers.kis.overseas_orders.asyncio.sleep", AsyncMock()
    )
    # hk 8059: symbol/order hints come from the DB in production; these tests
    # exercise the day/side stages only, so no ledger or holdings are known.
    from app.services.kis_us_history_narrowing import PartitionHints

    async def no_hints(day: str, side: str) -> PartitionHints:
        return PartitionHints()

    monkeypatch.setattr(svc, "ledger_hints_provider", lambda *a, **k: no_hints)
    return svc, broker


def _window(day1: int, day2: int) -> dict:
    return {
        "days": 2,
        "start_at": datetime(2026, 12, day1, 10, tzinfo=KST),
        "end_at": datetime(2026, 12, day2, 10, tzinfo=KST),
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_narrow_strategy_reads_every_row_once(monkeypatch):
    rows = [
        _row("A1", "20261201", "02", "100000"),
        _row("A2", "20261201", "01", "110000"),
        # 20261202 has 3 rows: the day query itself needs a continuation page
        _row("B1", "20261202", "02", "100000"),
        _row("B2", "20261202", "02", "110000"),
        _row("B3", "20261202", "01", "120000"),
    ]
    svc, broker = _install(monkeypatch, rows)

    orders, errors = await svc._fetch_kis_overseas_filled(**_window(1, 2))

    assert errors == []
    assert sorted(o["order_id"] for o in orders) == ["A1", "A2", "B1", "B2", "B3"]
    assert len({(o["order_id"], o["fill_seq"]) for o in orders}) == len(orders)
    # wide window, then day 1 whole-day, day 2 whole-day (fails), day 2 by side
    assert broker.queries == [
        ("20261201", "20261202", "00"),
        ("20261201", "20261201", "00"),
        ("20261202", "20261202", "00"),
        ("20261202", "20261202", "01"),
        ("20261202", "20261202", "02"),
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unprovable_window_fails_closed_without_partial_rows(monkeypatch):
    rows = [
        _row("A1", "20261201", "02"),
        # 3 buys on one day: the (day, buy) partition still needs page 2
        _row("B1", "20261202", "02", "100000"),
        _row("B2", "20261202", "02", "110000"),
        _row("B3", "20261202", "02", "120000"),
    ]
    svc, _ = _install(monkeypatch, rows)

    orders, errors = await svc._fetch_kis_overseas_filled(**_window(1, 2))

    assert orders == []
    assert len(errors) == 1 and errors[0]["market"] == "us"
    assert "reason=narrowed_partition_incomplete" in errors[0]["error"]
    assert "day=20261202 side=02" in errors[0]["error"]
    # hk 8059: the symbol stage is tried next but the ledger knows no order
    assert "symbol=SMH orders=none" in errors[0]["error"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_single_day_window_goes_straight_to_sides(monkeypatch):
    rows = [
        _row("S1", "20261202", "01", "100000"),
        _row("S2", "20261202", "01", "110000"),
        _row("S3", "20261202", "01", "120000"),  # wide day read fails
    ]
    svc, broker = _install(monkeypatch, rows)

    # 3 sells on the only day: the sell partition fails -> fail closed
    orders, errors = await svc._fetch_kis_overseas_filled(
        days=1,
        start_at=datetime(2026, 12, 2, 1, tzinfo=KST),
        end_at=datetime(2026, 12, 2, 10, tzinfo=KST),
    )
    assert orders == []
    assert "narrowed_partition_incomplete" in errors[0]["error"]
    assert broker.queries == [
        ("20261202", "20261202", "00"),
        ("20261202", "20261202", "01"),
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wide_read_that_fits_one_page_is_not_narrowed(monkeypatch):
    rows = [_row("A1", "20261201", "02"), _row("B1", "20261202", "01")]
    svc, broker = _install(monkeypatch, rows)

    orders, errors = await svc._fetch_kis_overseas_filled(**_window(1, 2))

    assert errors == []
    assert [o["order_id"] for o in orders] == ["A1", "B1"]
    assert broker.queries == [("20261201", "20261202", "00")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_window_too_wide_to_partition_fails_closed(monkeypatch):
    rows = [_row(f"R{i}", "20261201", "02", f"1{i:05d}") for i in range(3)]
    svc, broker = _install(monkeypatch, rows)

    orders, errors = await svc._fetch_kis_overseas_filled(
        days=30,
        start_at=datetime(2026, 11, 1, 10, tzinfo=KST),
        end_at=datetime(2026, 12, 2, 10, tzinfo=KST),
    )

    assert orders == []
    assert "reason=window_too_wide_to_partition" in errors[0]["error"]
    assert len(broker.queries) == 1  # only the wide attempt was made


@pytest.mark.unit
@pytest.mark.asyncio
async def test_other_errors_are_not_narrowed(monkeypatch):
    from app.services import filled_orders_service as svc

    fake_kis = MagicMock()
    fake_kis.inquire_daily_order_overseas = AsyncMock(
        side_effect=RuntimeError("KIS overseas daily order history truncated")
    )
    monkeypatch.setattr(svc, "KISClient", lambda: fake_kis)

    orders, errors = await svc._fetch_kis_overseas_filled(**_window(1, 2))

    assert orders == []
    assert errors[0]["market"] == "us"
    fake_kis.inquire_daily_order_overseas.assert_awaited_once()

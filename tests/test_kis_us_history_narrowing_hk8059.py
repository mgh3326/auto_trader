"""hk 8059 — KIS US history narrowing continues past day/side to symbol and order.

hk 8026 production incident (2026-12-02 12:15 KST): the (20261201, sell) partition
still needs a continuation page and page 2 always answers SYDB0050, so the fetch
failed closed with ``narrowed_partition_incomplete``. The fake broker below
reproduces that: page 2 never works, a query only succeeds if its result fits one
page. Symbol hints come from a stub provider (production reads the live order
ledger and the held symbols).
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.timezone import KST
from app.services.kis_us_history_narrowing import PartitionHints

PAGE_SIZE = 2


def _row(
    odno: str,
    pdno: str,
    side: str = "01",
    ord_dt: str = "20261201",
    price: str = "250.00",
    tmd: str = "100000",
) -> dict:
    return {
        "odno": odno,
        "pdno": pdno,
        "sll_buy_dvsn_cd": side,
        "ft_ccld_qty": "1",
        "ft_ccld_unpr3": price,
        "ft_ccld_amt3": price,
        "ord_dt": ord_dt,
        "ord_tmd": tmd,
    }


class FakeKisBroker:
    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.queries: list[tuple[str, str, str, str]] = []  # distinct
        self.calls: dict[tuple[str, str, str, str], int] = {}

    async def request(self, method, url, **kwargs):
        p = kwargs["params"]
        key = (p["ORD_STRT_DT"], p["ORD_END_DT"], p["SLL_BUY_DVSN"], p["PDNO"])
        if p["CTX_AREA_NK200"]:
            return {"rt_cd": "1", "msg_cd": "SYDB0050", "msg1": "retry"}
        if key not in self.queries:
            self.queries.append(key)
        self.calls[key] = self.calls.get(key, 0) + 1
        start, end, side, pdno = key
        matching = [
            r
            for r in self.rows
            if start <= r["ord_dt"] <= end
            and side in ("00", r["sll_buy_dvsn_cd"])
            and (not pdno or r["pdno"] == pdno)
        ]
        more = len(matching) > PAGE_SIZE
        return {
            "rt_cd": "0",
            "output1": matching[:PAGE_SIZE],
            "ctx_area_fk200": "FK" if more else "",
            "ctx_area_nk200": "NK" if more else "",
        }


def _install(monkeypatch, rows: list[dict], hints: dict | Exception | None = None):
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

    async def provider(day: str, side: str) -> PartitionHints:
        if isinstance(hints, Exception):
            raise hints
        return (hints or {}).get((day, side), PartitionHints())

    monkeypatch.setattr(svc, "ledger_hints_provider", lambda *a, **k: provider)
    return svc, broker


def _one_day() -> dict:
    return {
        "days": 1,
        "start_at": datetime(2026, 12, 1, 1, tzinfo=KST),
        "end_at": datetime(2026, 12, 1, 23, tzinfo=KST),
    }


def _hints(*symbols: str, orders: dict | None = None) -> PartitionHints:
    return PartitionHints(
        symbols=frozenset(symbols),
        orders={k: frozenset(v) for k, v in (orders or {}).items()},
        basis=("live_order_ledger",),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_side_partition_narrows_to_one_read_per_symbol(monkeypatch):
    rows = [
        _row("S1", "SMH"),
        _row("S2", "SMH"),
        _row("N1", "NVDA"),  # 3 sells in the (day, sell) partition -> multi-page
        _row("B1", "SMH", side="02"),
    ]
    svc, broker = _install(
        monkeypatch, rows, {("20261201", "01"): _hints("SMH", "NVDA")}
    )

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert errors == []
    assert sorted(o["order_id"] for o in orders) == ["B1", "N1", "S1", "S2"]
    assert broker.queries == [
        ("20261201", "20261201", "00", ""),
        ("20261201", "20261201", "01", ""),
        ("20261201", "20261201", "01", "NVDA"),
        ("20261201", "20261201", "01", "SMH"),
        ("20261201", "20261201", "02", ""),
    ]
    # each symbol partition is read exactly once (no per-order fallback)
    assert broker.calls[("20261201", "20261201", "01", "SMH")] == 1
    assert broker.calls[("20261201", "20261201", "01", "NVDA")] == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_symbols_seen_on_page_one_are_added_to_the_hints(monkeypatch):
    rows = [_row("S1", "SMH"), _row("N1", "NVDA"), _row("A1", "AMD")]
    # the ledger only knows SMH; NVDA is on page one of the failing partition
    svc, broker = _install(monkeypatch, rows, {("20261201", "01"): _hints("SMH")})

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert errors == []
    symbols_read = {q[3] for q in broker.queries if q[3]}
    assert symbols_read == {"SMH", "NVDA"}
    # AMD sits on page two of the partition, is not in the ledger and not held:
    # the documented residual gap (it cannot be discovered by any query).
    assert sorted(o["order_id"] for o in orders) == ["N1", "S1"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_multi_page_symbol_reads_each_known_order(monkeypatch):
    rows = [_row("S1", "SMH"), _row("S2", "SMH"), _row("S3", "SMH")]
    svc, broker = _install(
        monkeypatch,
        rows,
        # S3 is an external order unknown to the ledger and lives on page two
        {("20261201", "01"): _hints("SMH", orders={"SMH": {"S1", "S2"}})},
    )

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert errors == []
    assert sorted(o["order_id"] for o in orders) == ["S1", "S2"]
    # the failed symbol read (1 attempt + 3 restarts) + one narrow read per order
    assert broker.calls[("20261201", "20261201", "01", "SMH")] == 4 + 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_known_order_beyond_page_one_fails_closed_naming_it(monkeypatch):
    rows = [_row("S1", "SMH"), _row("S2", "SMH"), _row("S3", "SMH")]
    svc, _ = _install(
        monkeypatch,
        rows,
        {("20261201", "01"): _hints("SMH", orders={"SMH": {"S1", "S2", "S3"}})},
    )

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert orders == []  # never a partial read
    assert len(errors) == 1 and errors[0]["market"] == "us"
    assert "reason=narrowed_partition_incomplete" in errors[0]["error"]
    assert "day=20261201 side=01 symbol=SMH order=S3" in errors[0]["error"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_multi_page_symbol_without_ledger_orders_fails_closed(monkeypatch):
    rows = [_row("S1", "SMH"), _row("S2", "SMH"), _row("S3", "SMH")]
    svc, _ = _install(monkeypatch, rows, {("20261201", "01"): _hints("SMH")})

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert orders == []
    assert "day=20261201 side=01 symbol=SMH orders=none" in errors[0]["error"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unavailable_hints_fail_closed_with_the_partition_named(monkeypatch):
    rows = [_row("S1", "SMH"), _row("S2", "SMH"), _row("S3", "NVDA")]
    svc, _ = _install(monkeypatch, rows, RuntimeError("db down"))

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert orders == []
    assert "day=20261201 side=01 hints_unavailable=RuntimeError" in errors[0]["error"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_two_smh_orders_stay_separate(monkeypatch):
    # 448.85 (hk 8059 evidence) and 453.42 are different orders on the same symbol
    rows = [
        _row("0000448", "SMH", price="448.85", tmd="140000"),
        _row("0000453", "SMH", price="453.42", tmd="150000"),
        _row("0000151", "NVDA", price="151.30", tmd="160000"),
    ]
    svc, _ = _install(
        monkeypatch,
        rows,
        {("20261201", "01"): _hints("SMH", "NVDA")},
    )

    orders, errors = await svc._fetch_kis_overseas_filled(**_one_day())

    assert errors == []
    by_order = {o["order_id"]: o for o in orders}
    assert set(by_order) == {"0000448", "0000453", "0000151"}
    assert by_order["0000448"]["price"] != by_order["0000453"]["price"]


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _stmt):
        return _FakeResult(self._rows)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ledger_hints_provider_maps_day_side_orders_and_held_symbols():
    from app.services.kis_us_history_narrowing import ledger_hints_provider

    ledger_rows = [
        # KST 2026-12-01 23:30 sell SMH order 0000448 (leading zeros stripped)
        ("SMH", "sell", "0000448", datetime(2026, 12, 1, 23, 30, tzinfo=KST)),
        ("NVDA", "buy", "151", datetime(2026, 12, 1, 23, 40, tzinfo=KST)),
        ("BRK.B", "sell", "77", datetime(2026, 12, 2, 0, 5, tzinfo=KST)),
        ("XXX", "hold", "1", datetime(2026, 12, 1, 9, tzinfo=KST)),  # unknown side
    ]
    kis = MagicMock()
    kis.fetch_my_us_stocks = AsyncMock(return_value=[{"ovrs_pdno": "TSLA"}])
    provider = ledger_hints_provider(
        kis,
        datetime(2026, 12, 1, 1, tzinfo=KST),
        datetime(2026, 12, 2, 10, tzinfo=KST),
        session_factory=lambda: _FakeSession(ledger_rows),
    )

    sell = await provider("20261201", "01")
    buy = await provider("20261201", "02")

    assert sell.symbols == {"SMH", "TSLA", "BRK.B"}  # BRK.B is dated the next day
    assert sell.orders["SMH"] == {"448"}
    assert buy.symbols == {"NVDA", "TSLA"}
    assert buy.orders == {"NVDA": {"151"}}
    assert "live_order_ledger" in sell.basis and "held_symbols" in sell.basis
    kis.fetch_my_us_stocks.assert_awaited_once()  # holdings read once, cached

"""ROB-703 — PaperLimitOrderService place/reconcile/cancel/list integration tests.

Heavy integration tests against the shared ``db_session`` fixture (Postgres
``public`` schemas pre-built via ``Base.metadata.create_all``). OHLCV fetch
is monkeypatched to return canned bars, so these tests do not require live
Upbit connectivity.

ROB-1296: that last sentence was aspirational. Canned bars cover the fill
decision, but booking a crypto fill also calls
``PaperTradingService._fetch_current_price`` -> ``fetch_multiple_current_prices``,
which reached ``api.upbit.com`` for real. The autouse fixture below closes that
second path so the docstring is now accurate.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pandas as pd
import pytest

from app.core.timezone import KST, now_kst
from app.services.paper_limit_order_service import (
    PaperLimitOrderService,
    _first_crossing_bar_start,
)
from app.services.paper_trading_service import PaperTradingService


@pytest.fixture(autouse=True)
def _offline_crypto_spot_prices(monkeypatch):
    """Serve the crypto spot price these paper fills need, without Upbit.

    ``_fetch_current_price`` raises when a crypto price is missing, so leaving
    this unmocked did not merely skip a lookup — it pushed the booking path down
    an error branch that happened not to change these assertions. A deterministic
    quote models the funded, priceable account the tests describe.
    """

    async def _prices(symbols):
        return dict.fromkeys(symbols, 90_000_000.0)

    monkeypatch.setattr(
        "app.services.paper_trading_service.fetch_multiple_current_prices", _prices
    )


def _candle(low: Decimal, high: Decimal, timestamp: dt.datetime | None = None) -> Any:
    class _C:
        pass

    c = _C()
    c.low = low
    c.high = high
    c.timestamp = timestamp or (now_kst() + dt.timedelta(minutes=2)).replace(
        second=0, microsecond=0, tzinfo=None
    )
    return c


def _uniq(prefix: str) -> str:
    """Per-test unique account name (shared ``db_session`` does not rollback)."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _upbit_day_start(ts: dt.datetime) -> dt.datetime:
    aware = ts.replace(tzinfo=now_kst().tzinfo) if ts.tzinfo is None else ts
    aware = aware.astimezone(now_kst().tzinfo)
    day = aware.date() if aware.hour >= 9 else aware.date() - dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(9), tzinfo=aware.tzinfo)


def _dated_bar(low: Decimal, high: Decimal, timestamp: dt.datetime) -> Any:
    return _candle(low, high, timestamp.replace(tzinfo=None))


def _before_end(bars: list[Any], end: dt.datetime | None) -> list[Any]:
    if end is None:
        return bars
    if end.tzinfo is None:
        cutoff = (
            end.replace(tzinfo=dt.UTC).astimezone(now_kst().tzinfo).replace(tzinfo=None)
        )
    else:
        cutoff = end.astimezone(now_kst().tzinfo).replace(tzinfo=None)
    return [bar for bar in bars if bar.timestamp < cutoff]


def _on_upbit_day_before_end(
    bars: list[Any], end: dt.datetime, *, side: str = "buy"
) -> list[Any]:
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt.UTC).astimezone(now_kst().tzinfo)
    day_start = _upbit_day_start(end - dt.timedelta(seconds=1))
    page = [
        bar
        for bar in _before_end(bars, end)
        if _upbit_day_start(bar.timestamp) == day_start
    ]
    # A boundary candle proves the fake page set covers the full candidate day;
    # production treats an empty page before required_start as incomplete.
    if day_start.replace(tzinfo=None) < end.replace(tzinfo=None):
        low, high = (
            (Decimal("110000000"), Decimal("111000000"))
            if side == "buy"
            else (Decimal("100000"), Decimal("200000"))
        )
        page.append(_dated_bar(low, high, day_start))
    return page


def _scan_page(
    bars: list[Any],
    period: str,
    end: dt.datetime | None,
    *,
    side: str = "buy",
) -> list[Any]:
    if period == "day":
        return _before_end(bars, end)
    return _on_upbit_day_before_end(bars, end, side=side) if end is not None else []


def _patch_ohlcv(monkeypatch: pytest.MonkeyPatch, fetcher: Any) -> None:
    import app.services.paper_limit_order_service as paper_limit_service

    monkeypatch.setattr(paper_limit_service, "get_ohlcv", fetcher)

    async def _daily_page(symbol: str, end: dt.datetime) -> list[Any]:
        return await fetcher(symbol, "crypto", "day", 200, end=end)

    monkeypatch.setattr(paper_limit_service, "_fetch_upbit_daily_page", _daily_page)


# Upbit's day cut is 09:00 KST. Placement at 08:57 and reconcile at 09:02 put the
# reconcile window across that cut. The reconcile tests below pin the clock to
# these instants so they do not depend on when the suite runs.
BOUNDARY_PLACED_AT = dt.datetime(2026, 11, 24, 8, 57, tzinfo=KST)
BOUNDARY_RECONCILE_AT = dt.datetime(2026, 11, 24, 9, 2, tzinfo=KST)
PAPER_TEST_NOW = dt.datetime(2026, 11, 24, 12, 0, tzinfo=KST)


def _pin_now(monkeypatch: pytest.MonkeyPatch, at: dt.datetime) -> None:
    """Pin ``now_kst`` in this test module and in the service module to ``at``."""
    import app.services.paper_limit_order_service as paper_limit_service

    def _now() -> dt.datetime:
        return at

    monkeypatch.setattr(paper_limit_service, "now_kst", _now)
    monkeypatch.setitem(globals(), "now_kst", _now)


@pytest.fixture(autouse=True)
def paper_test_clock(monkeypatch: pytest.MonkeyPatch) -> dt.datetime:
    """Give every test in this file a stable KST clock away from day cuts."""
    _pin_now(monkeypatch, PAPER_TEST_NOW)
    return PAPER_TEST_NOW


@pytest.fixture
def boundary_clock(
    monkeypatch: pytest.MonkeyPatch, paper_test_clock: dt.datetime
) -> dt.datetime:
    """Placement clock: 08:57 KST, the instant the boundary tests place at."""
    _pin_now(monkeypatch, BOUNDARY_PLACED_AT)
    return BOUNDARY_PLACED_AT


def test_first_crossing_bar_helper_ignores_touch_before_placement() -> None:
    placed_at = dt.datetime(2026, 11, 1, 12, 0, tzinfo=now_kst().tzinfo)
    day = _upbit_day_start(placed_at)
    daily = [_dated_bar(Decimal("1"), Decimal("3"), day)]
    found = _first_crossing_bar_start(
        side="buy",
        limit_price=Decimal("2"),
        daily_bars=daily,
        minute_bars=[
            _dated_bar(Decimal("1"), Decimal("3"), placed_at - dt.timedelta(minutes=1))
        ],
        placed_at=placed_at,
        current_day_start=day,
    )
    assert found is None


@pytest.mark.asyncio
async def test_daily_page_uses_end_aware_raw_fetcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.paper_limit_order_service as paper_limit_service

    expected_end = dt.datetime(2026, 11, 6, 15, 0)
    calls = []

    async def _raw_fetch(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame(
            [
                {
                    "date": dt.date(2026, 11, 6),
                    "open": 1,
                    "high": 2,
                    "low": 1,
                    "close": 2,
                    "volume": 3,
                    "value": 4,
                }
            ]
        )

    monkeypatch.setattr(paper_limit_service, "_fetch_ohlcv_raw", _raw_fetch)
    bars = await paper_limit_service._fetch_upbit_daily_page(
        "KRW-BTC", end=expected_end
    )
    assert calls == [
        {
            "market": "KRW-BTC",
            "days": 200,
            "period": "day",
            "end_date": expected_end,
        }
    ]
    assert len(bars) == 1
    assert bars[0].timestamp == dt.datetime(2026, 11, 6)


@pytest.mark.asyncio
async def test_reconcile_fills_touch_three_days_before_call_at_bar_start(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-old-touch"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    order = await db_session.get(PaperPendingOrder, placed["order_id"])
    placed_at = now_kst() - dt.timedelta(days=4)
    order.placed_at = placed_at
    await db_session.commit()
    trigger = _upbit_day_start(placed_at) + dt.timedelta(days=1, hours=2, minutes=15)
    daily = [
        _dated_bar(
            Decimal("91000000"), Decimal("92000000"), _upbit_day_start(placed_at)
        ),
        _dated_bar(Decimal("89000000"), Decimal("91000000"), _upbit_day_start(trigger)),
    ]
    minute = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        if period == "day":
            return _before_end(daily, end)
        return _on_upbit_day_before_end(minute, end) if end else []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=now_kst() + dt.timedelta(minutes=5)
    )
    detail = await svc.get_pending_order(
        account_id=acct.id, order_id=placed["order_id"]
    )
    assert res["filled"] == 1
    assert detail["filled_at"] == trigger
    assert detail["fill_basis"] == "simulated_bar_touch"
    assert detail["fill_bar_start"] == trigger
    assert res["filled_orders"][0]["fill_bar_start"] == trigger.isoformat()
    all_orders = await svc.list_pending_orders(account_id=acct.id, status=None)
    assert all_orders[0]["fill_basis"] == "simulated_bar_touch"
    from app.mcp_server.tooling.paper_limit_order_handler import _serialize_order

    assert _serialize_order(all_orders[0])["fill_bar_start"] == trigger.isoformat()


@pytest.mark.asyncio
async def test_reconcile_includes_placement_before_0900_kst(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-pre-0900"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    placed_at = now_kst().replace(hour=8, minute=0, second=0, microsecond=0)
    trigger = placed_at + dt.timedelta(minutes=30)
    placement_day = _upbit_day_start(placed_at)
    daily = [_dated_bar(Decimal("89000000"), Decimal("91000000"), placement_day)]
    minute = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]
    effective_now = placed_at.replace(hour=10)

    from app.models.paper_trading import PaperPendingOrder

    order = await db_session.get(PaperPendingOrder, placed["order_id"])
    order.placed_at = placed_at
    await db_session.commit()

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        if period == "day":
            return _before_end(daily, end)
        return _on_upbit_day_before_end(minute, end) if end else []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(account_id=acct.id, now=effective_now)
    detail = await svc.get_pending_order(
        account_id=acct.id, order_id=placed["order_id"]
    )
    assert res["filled"] == 1
    assert detail["filled_at"] == trigger


@pytest.mark.asyncio
async def test_reconcile_request_budget_exhaustion_is_incomplete(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.paper_limit_order_service as paper_limit_service
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-request-budget"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("50000000"),
        amount=Decimal("100000"),
    )
    row = await db_session.get(PaperPendingOrder, placed["order_id"])
    row.placed_at = now_kst() - dt.timedelta(days=2)
    await db_session.commit()
    placement_day = _upbit_day_start(row.placed_at)
    daily = [_dated_bar(Decimal("89000000"), Decimal("91000000"), placement_day)]
    calls = []
    monkeypatch.setattr(paper_limit_service, "_MAX_OHLCV_REQUESTS_PER_ORDER", 1)

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        calls.append(period)
        return _before_end(daily, end) if period == "day" else []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(account_id=acct.id)
    assert res["filled"] == 0
    assert res["scan_incomplete"] == 1
    assert calls == ["day"]
    assert (
        await svc.get_pending_order(account_id=acct.id, order_id=placed["order_id"])
    )["status"] == "pending"


@pytest.mark.asyncio
async def test_reconcile_minute_fetch_failure_isolated_and_counted(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-incomplete"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    ids = {}
    for symbol in ("KRW-ETH", "KRW-BTC"):
        placed = await svc.place_limit_order(
            account_id=acct.id,
            symbol=symbol,
            side="buy",
            limit_price=Decimal("90000000"),
            amount=Decimal("100000"),
        )
        ids[symbol] = placed["order_id"]
        row = await db_session.get(PaperPendingOrder, placed["order_id"])
        row.placed_at = now_kst() - dt.timedelta(days=2)
    await db_session.commit()
    placed_at = now_kst() - dt.timedelta(days=2)
    trigger = _upbit_day_start(placed_at) + dt.timedelta(days=1, hours=3)
    daily = [
        _dated_bar(
            Decimal("91000000"), Decimal("92000000"), _upbit_day_start(placed_at)
        ),
        _dated_bar(Decimal("89000000"), Decimal("91000000"), _upbit_day_start(trigger)),
    ]
    minute = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        if period == "day":
            return _before_end(daily, end)
        if symbol == "KRW-ETH":
            raise RuntimeError("fake OHLCV failure")
        return _on_upbit_day_before_end(minute, end) if end else []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(account_id=acct.id)
    assert res["filled"] == 1
    assert res["scan_incomplete"] == 1
    assert (await svc.get_pending_order(account_id=acct.id, order_id=ids["KRW-ETH"]))[
        "status"
    ] == "pending"
    assert (await svc.get_pending_order(account_id=acct.id, order_id=ids["KRW-BTC"]))[
        "status"
    ] == "filled"


@pytest.mark.asyncio
async def test_reconcile_applies_orders_in_trigger_bar_order(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-trigger-order"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    day_start = _upbit_day_start(now_kst()) - dt.timedelta(days=1)
    placed_early = day_start + dt.timedelta(hours=10)
    placed_late = day_start + dt.timedelta(hours=11)
    trigger_early = day_start + dt.timedelta(hours=12)
    trigger_late = day_start + dt.timedelta(hours=13)
    for symbol in ("KRW-BTC", "KRW-ETH"):
        placed = await svc.place_limit_order(
            account_id=acct.id,
            symbol=symbol,
            side="buy",
            limit_price=Decimal("90000000"),
            amount=Decimal("100000"),
        )
        row = await db_session.get(PaperPendingOrder, placed["order_id"])
        row.placed_at = placed_early if symbol == "KRW-BTC" else placed_late
    await db_session.commit()
    effective_now = day_start + dt.timedelta(hours=14)
    daily = [_dated_bar(Decimal("89000000"), Decimal("91000000"), day_start)]

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        if period == "day":
            return _before_end(daily, end)
        trigger = trigger_early if symbol == "KRW-ETH" else trigger_late
        bars = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]
        return _on_upbit_day_before_end(bars, end) if end else []

    _patch_ohlcv(monkeypatch, _bars)
    applied = []
    execute_order = svc.pts.execute_order

    async def _tracked_execute_order(**kwargs):
        applied.append(kwargs["symbol"])
        return await execute_order(**kwargs)

    monkeypatch.setattr(svc.pts, "execute_order", _tracked_execute_order)
    res = await svc.reconcile_pending_orders(account_id=acct.id, now=effective_now)
    assert res["filled"] == 2, res
    assert applied == ["KRW-ETH", "KRW-BTC"]


@pytest.mark.asyncio
async def test_reconcile_no_touch_stays_pending_with_bounded_requests(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-no-touch-bound"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("50000000"),
        amount=Decimal("100000"),
    )
    row = await db_session.get(PaperPendingOrder, placed["order_id"])
    row.placed_at = now_kst() - dt.timedelta(days=3)
    await db_session.commit()
    calls = 0

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        nonlocal calls
        calls += 1
        if period == "day":
            return _before_end(
                [
                    _dated_bar(
                        Decimal("89000000"),
                        Decimal("91000000"),
                        _upbit_day_start(row.placed_at),
                    )
                ],
                end,
            )
        return []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=now_kst() + dt.timedelta(minutes=5)
    )
    assert res["filled"] == 0
    assert await svc.list_pending_orders(account_id=acct.id)
    # At most one daily request plus 8 one-minute pages for each edge day.
    assert calls <= 17


@pytest.mark.asyncio
async def test_place_limit_buy_rests_and_reserves_cash(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-a"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    out = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    assert out["success"], out
    assert out["status"] == "pending"
    assert out["reserved_krw"] > Decimal("0")
    cash = await pts.get_cash_balance(acct.id)
    assert cash["krw"] < Decimal("1000000"), (
        "placing a resting buy must reserve cash against cash_krw"
    )


@pytest.mark.asyncio
async def test_place_limit_rejects_inactive_account(
    db_session: Any,
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-inactive"), initial_capital_krw=Decimal("1000000")
    )
    acct.is_active = False
    await db_session.commit()
    svc = PaperLimitOrderService(db_session)
    out = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    assert not out["success"]
    assert "inactive" in out["error"].lower()


@pytest.mark.asyncio
async def test_place_limit_rejects_below_min_notional(
    db_session: Any,
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-min"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    out = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("1000"),  # < 5000 KRW Upbit minimum
    )
    assert not out["success"]
    assert "minimum" in out["error"].lower()


@pytest.mark.asyncio
async def test_reconcile_fills_when_market_crosses(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-b"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    place = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    order_id = place["order_id"]

    bar = _candle(Decimal("89000000"), Decimal("91000000"))

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        return _scan_page([bar], period, end)

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=BOUNDARY_RECONCILE_AT
    )
    assert res["success"]
    assert res["filled"] == 1
    assert res["reconciled"] == 1

    pending = await svc.list_pending_orders(account_id=acct.id)
    assert pending == [], "filled order must drop out of pending listing"

    detail = await svc.get_pending_order(account_id=acct.id, order_id=order_id)
    assert detail["status"] == "filled"
    assert detail["fill_price"] == Decimal("90000000")
    assert detail["paper_trade_id"] is not None

    positions = await pts.get_positions(acct.id)
    assert any(p["symbol"] == "KRW-BTC" for p in positions), (
        "filled resting buy must produce an open PaperPosition"
    )


@pytest.mark.asyncio
async def test_reconcile_fills_across_upbit_day_cut_placed_0857_reconciled_0902(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    """Placement 08:57 KST, crossing candle 09:01 KST, reconcile 09:02 KST.

    The 09:01 candle is on the new Upbit day, so the scan walks back from the
    current day to the placement day. The daily fake must serve a bar on the
    placement day, or that backward walk gets an empty page and the scan is
    marked incomplete (nothing fills). Real Upbit history always has that bar.
    """
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-boundary"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    assert placed["success"], placed
    trigger = dt.datetime(2026, 11, 24, 9, 1, tzinfo=KST)
    daily = [
        _dated_bar(
            Decimal("89000000"),
            Decimal("91000000"),
            _upbit_day_start(BOUNDARY_PLACED_AT),
        )
    ]
    minute = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        if period == "day":
            return _before_end(daily, end)
        return _on_upbit_day_before_end(minute, end) if end else []

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=BOUNDARY_RECONCILE_AT
    )
    detail = await svc.get_pending_order(
        account_id=acct.id, order_id=placed["order_id"]
    )
    assert res["scan_incomplete"] == 0, res
    assert res["filled"] == 1, res
    assert detail["filled_at"] == trigger
    assert detail["fill_bar_start"] == trigger


@pytest.mark.asyncio
async def test_reconcile_no_cross_stays_pending(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-c"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("50000000"),  # far below current bar
        amount=Decimal("100000"),
    )

    bar = _candle(Decimal("89000000"), Decimal("91000000"))

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        return _scan_page([bar], period, end)

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(account_id=acct.id)
    assert res["filled"] == 0
    pending = await svc.list_pending_orders(account_id=acct.id)
    assert len(pending) == 1
    assert pending[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_cancel_pending_order_releases_reservation(
    db_session: Any,
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-d"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    place = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    cash_before_cancel = (await pts.get_cash_balance(acct.id))["krw"]
    out = await svc.cancel_pending_order(account_id=acct.id, order_id=place["order_id"])
    assert out["success"]
    assert out["status"] == "cancelled"
    cash_after_cancel = (await pts.get_cash_balance(acct.id))["krw"]
    assert cash_after_cancel > cash_before_cancel, (
        "cancel must release reserved_krw back to cash_krw"
    )


@pytest.mark.asyncio
async def test_reconcile_does_not_fill_if_cancel_wins_during_scan(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("paper-cancel-during-scan"), initial_capital_krw=Decimal("1000000")
    )
    account_id = acct.id
    svc = PaperLimitOrderService(db_session)
    placed = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    order = await db_session.get(PaperPendingOrder, placed["order_id"])
    placed_at = now_kst() - dt.timedelta(hours=1)
    order.placed_at = placed_at
    await db_session.commit()
    day_start = _upbit_day_start(placed_at)
    daily = [_dated_bar(Decimal("89000000"), Decimal("91000000"), day_start)]
    trigger = placed_at + dt.timedelta(minutes=10)
    minute = [_dated_bar(Decimal("88000000"), Decimal("91000000"), trigger)]
    cancelled = False

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            result = await svc.cancel_pending_order(
                account_id=account_id, order_id=placed["order_id"]
            )
            assert result["success"]
        bars = daily if period == "day" else minute
        return _scan_page(bars, period, end)

    _patch_ohlcv(monkeypatch, _bars)
    result = await svc.reconcile_pending_orders(
        account_id=account_id, now=placed_at + dt.timedelta(hours=2)
    )
    detail = await svc.get_pending_order(
        account_id=account_id, order_id=placed["order_id"]
    )
    assert result["filled"] == 0
    assert detail["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_missing_order_returns_error(
    db_session: Any,
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-missing"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    out = await svc.cancel_pending_order(account_id=acct.id, order_id=99999999)
    assert not out["success"]
    assert "not found" in out["error"].lower()


@pytest.mark.asyncio
async def test_reconcile_sell_fills_when_high_touches(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    """Buy limit then reconcile a sell limit at a higher price — both fill."""
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-e"), initial_capital_krw=Decimal("5000000")
    )
    svc = PaperLimitOrderService(db_session)

    buy = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("200000"),  # buys ~0.002 BTC
    )
    assert buy["success"]

    bar = _candle(Decimal("89000000"), Decimal("91000000"))

    async def _bars_cross(symbol, market, period, count, end=None):  # noqa: ARG001
        # dips enough to trigger the buy
        return _scan_page([bar], period, end)

    _patch_ohlcv(monkeypatch, _bars_cross)
    await svc.reconcile_pending_orders(account_id=acct.id, now=BOUNDARY_RECONCILE_AT)
    positions = await pts.get_positions(acct.id)
    btc_pos = next(p for p in positions if p["symbol"] == "KRW-BTC")
    sell = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="sell",
        limit_price=Decimal("100000000"),
        quantity=btc_pos["quantity"],
    )
    assert sell["success"]

    high_bar = _candle(Decimal("98000000"), Decimal("101000000"))

    async def _bars_high(symbol, market, period, count, end=None):  # noqa: ARG001
        # rises enough to trigger the sell
        return _scan_page([high_bar], period, end, side="sell")

    _patch_ohlcv(monkeypatch, _bars_high)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=now_kst() + dt.timedelta(minutes=5)
    )
    assert res["filled"] == 1
    detail = await svc.get_pending_order(account_id=acct.id, order_id=sell["order_id"])
    assert detail["status"] == "filled"
    assert detail["fill_price"] == Decimal("100000000")


@pytest.mark.asyncio
async def test_reconcile_handles_tz_naive_upbit_timestamps(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    """Real Upbit candles carry tz-NAIVE timestamps; placed_at is tz-aware.
    Reconcile must not raise TypeError comparing them (blocker #1)."""
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-tz"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    # candle AFTER placement, tz-NAIVE (as real Upbit candle_date_time_kst is), low crosses
    naive_after = now_kst().replace(tzinfo=None) + dt.timedelta(minutes=1)

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        return _scan_page(
            [_candle(Decimal("89000000"), Decimal("91000000"), naive_after)],
            period,
            end,
        )

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id, now=BOUNDARY_RECONCILE_AT
    )
    assert res["filled"] == 1, res  # must fill, not crash


@pytest.mark.asyncio
async def test_reconcile_excludes_bars_before_placement(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit must not fill on price action BEFORE it was placed (no look-ahead)."""
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-pre"), initial_capital_krw=Decimal("1000000")
    )
    svc = PaperLimitOrderService(db_session)
    await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    # only a crossing candle BEFORE placement exists -> must stay pending
    naive_before = now_kst().replace(tzinfo=None) - dt.timedelta(minutes=5)

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        return _before_end(
            [_candle(Decimal("89000000"), Decimal("91000000"), naive_before)], end
        )

    _patch_ohlcv(monkeypatch, _bars)
    res = await svc.reconcile_pending_orders(
        account_id=acct.id,
        now=now_kst(),
    )
    assert res["filled"] == 0, res
    assert len(await svc.list_pending_orders(account_id=acct.id)) == 1


@pytest.mark.asyncio
async def test_reconcile_isolates_failure_no_double_fill(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    """A failing order in the batch must not abort the batch nor leave an
    already-booked trade re-fillable on the next reconcile (blocker #2)."""
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-iso"), initial_capital_krw=Decimal("1000000")
    )
    acct_id = acct.id
    svc = PaperLimitOrderService(db_session)
    # Order A: buy that will cross and fill fine.
    await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )
    ts = now_kst().replace(tzinfo=None) + dt.timedelta(minutes=1)

    async def _bars(symbol, market, period, count, end=None):  # noqa: ARG001
        return _scan_page(
            [_candle(Decimal("89000000"), Decimal("91000000"), ts)], period, end
        )

    _patch_ohlcv(monkeypatch, _bars)
    # Directly insert a crossing SELL pending order with no position -> execute_order raises.
    from app.models.paper_trading import PaperPendingOrder

    bad = PaperPendingOrder(
        account_id=acct_id,
        symbol="KRW-ETH",
        side="sell",
        order_type="limit",
        limit_price=Decimal("1000000"),
        quantity=Decimal("0.1"),
        reserved_krw=Decimal("0"),
        status="pending",
        placed_at=now_kst(),
    )
    db_session.add(bad)
    await db_session.commit()

    res = await svc.reconcile_pending_orders(
        account_id=acct_id,
        now=BOUNDARY_RECONCILE_AT,
    )
    assert res["filled"] == 1, res  # A filled; the bad sell did not abort the batch

    # A must now be 'filled' and NOT re-fillable.
    trades1 = await pts.get_trade_history(acct_id, limit=50)
    btc_trades1 = [t for t in trades1 if t["symbol"] == "KRW-BTC"]
    assert len(btc_trades1) == 1, btc_trades1
    await svc.reconcile_pending_orders(
        account_id=acct_id,
        now=BOUNDARY_RECONCILE_AT,
    )
    trades2 = await pts.get_trade_history(acct_id, limit=50)
    btc_trades2 = [t for t in trades2 if t["symbol"] == "KRW-BTC"]
    assert len(btc_trades2) == 1, f"double-fill: {btc_trades2}"


@pytest.mark.asyncio
async def test_place_sell_reserves_position_across_pending(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two resting sells cannot jointly exceed the held position (major #3)."""
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-sell"), initial_capital_krw=Decimal("100000000")
    )
    # establish a 0.002 BTC position via a market buy

    async def _price(symbol, itype):  # noqa: ARG001
        return Decimal("50000000")

    monkeypatch.setattr(pts, "_fetch_current_price", _price)
    await pts.execute_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        order_type="market",
        quantity=Decimal("0.002"),
    )
    svc = PaperLimitOrderService(db_session)
    first = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="sell",
        limit_price=Decimal("60000000"),
        quantity=Decimal("0.002"),
    )
    assert first["success"], first
    second = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="sell",
        limit_price=Decimal("61000000"),
        quantity=Decimal("0.002"),
    )
    assert not second["success"]
    assert (
        "sellable" in second["error"].lower()
        or "insufficient" in second["error"].lower()
    )


@pytest.mark.asyncio
async def test_place_sell_below_min_notional_rejected(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-min"), initial_capital_krw=Decimal("100000000")
    )

    async def _price(symbol, itype):  # noqa: ARG001
        return Decimal("50000000")

    monkeypatch.setattr(pts, "_fetch_current_price", _price)
    await pts.execute_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        order_type="market",
        quantity=Decimal("0.01"),
    )
    svc = PaperLimitOrderService(db_session)
    out = await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="sell",
        limit_price=Decimal("50000000"),
        quantity=Decimal("0.00001"),  # 500 KRW
    )
    assert not out["success"]
    assert "minimum" in out["error"].lower()


@pytest.mark.asyncio
async def test_reconcile_failure_does_not_skip_later_orders(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, boundary_clock: dt.datetime
) -> None:
    """A failing order EARLY in the batch must not skip a later crossed order in
    the SAME reconcile pass. Pre-fix, the except-branch rollback expired the
    pre-loaded ORM list so every later order raised MissingGreenlet and was
    silently skipped; the id-based loop fixes it (regression guard for fix A)."""
    from app.models.paper_trading import PaperPendingOrder

    pts = PaperTradingService(db_session)
    acct = await pts.create_account(
        name=_uniq("rob703-tail"), initial_capital_krw=Decimal("1000000")
    )
    # Bad SELL (no position) inserted FIRST -> lower placed_at, processed first,
    # raises inside execute_order -> triggers the per-order rollback.
    bad = PaperPendingOrder(
        account_id=acct.id,
        symbol="KRW-ETH",
        side="sell",
        order_type="limit",
        limit_price=Decimal("1000000"),
        quantity=Decimal("0.1"),
        reserved_krw=Decimal("0"),
        status="pending",
        placed_at=now_kst() - dt.timedelta(minutes=1),
    )
    db_session.add(bad)
    await db_session.commit()

    svc = PaperLimitOrderService(db_session)
    # Good BUY placed AFTER -> later placed_at, processed second, must still fill.
    await svc.place_limit_order(
        account_id=acct.id,
        symbol="KRW-BTC",
        side="buy",
        limit_price=Decimal("90000000"),
        amount=Decimal("100000"),
    )

    ts = now_kst().replace(tzinfo=None) + dt.timedelta(minutes=1)

    async def _bars(
        symbol: str, market: str, period: str, count: int, end: Any = None
    ) -> Any:
        if symbol == "KRW-ETH":  # sell limit 1_000_000 crossed by high 2_000_000
            return _scan_page(
                [_candle(Decimal("500000"), Decimal("2000000"), ts)],
                period,
                end,
                side="sell",
            )
        return _scan_page(
            [_candle(Decimal("89000000"), Decimal("91000000"), ts)], period, end
        )  # buy crossed

    _patch_ohlcv(monkeypatch, _bars)

    res = await svc.reconcile_pending_orders(
        account_id=acct.id,
        now=BOUNDARY_RECONCILE_AT,
    )
    # bad sell fails, but the later good buy MUST still fill in this same pass
    assert res["filled"] == 1, res
    pending = await svc.list_pending_orders(account_id=acct.id)
    assert not any(o["symbol"] == "KRW-BTC" for o in pending), (
        "the good buy must be filled, not left pending, after an earlier failure"
    )

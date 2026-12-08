"""hk 8577 — the per-account cash view (pure, no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.order_drafts.cash import CashSnapshot, build_cash_view
from app.services.order_drafts.store import StoredVersion

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")
#: Wednesday 2026-12-09 10:00 KST.
NOW = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


def draft(key: str, **overrides) -> StoredVersion:
    base = {
        "draft_key": key,
        "version": 1,
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "trigger": None,
        "limit_price": "70000.000000000000",
        "quantity": "10.000000000000000000",
        "max_notional": None,
        "currency": "KRW",
        "target_price": None,
        "stop_price": None,
        "reduce_basis": None,
        "quote_price": None,
        "quote_observed_at": None,
        "valid_until": "2026-12-14T09:00:00+00:00",
        "group_key": key,
        "source": "dots",
        "source_ref": None,
        "note": None,
        "created_by": "dots",
        "created_at": "2026-12-07T09:00:00+00:00",
        "open": True,
        "events": (),
    }
    return StoredVersion(**{**base, **overrides})


def snapshot(
    account: str = "kis:kis_live:" + "a" * 64,
    *,
    cash: dict | None = None,
    observed_at: datetime = NOW - timedelta(hours=3),
    reasons: tuple[str, ...] = (),
) -> CashSnapshot:
    return CashSnapshot(
        account, observed_at, {"KRW": "5000000"} if cash is None else cash, reasons
    )


def view(drafts, snapshots, now: datetime = NOW):
    return build_cash_view(drafts, snapshots, now=now)


def test_alternatives_in_one_group_count_once_at_their_max() -> None:
    drafts = [
        draft("a", group_key="g1"),  # 700,000
        draft("b", group_key="g1", limit_price="60000", quantity="20"),  # 1,200,000
        draft("c", group_key="g2", limit_price=None, max_notional="300000"),
        # A sell raises no buy money.
        draft("d", kind="reduce", side="sell", reduce_basis="x"),
    ]
    [entry] = view(drafts, {"kis_live": snapshot()})
    assert entry == {
        "account_mode": "kis_live",
        "currency": "KRW",
        "cash": "5000000",
        "cash_reason": None,
        "cash_observed_at": (NOW - timedelta(hours=3)).isoformat(),
        "open_buy_notional": "1500000",
        "open_buy_notional_reason": None,
        "cash_after_all": "3500000",
    }


def test_two_accounts_are_reported_separately() -> None:
    drafts = [
        draft("a", group_key="g1"),
        draft("b", group_key="g1", account_mode="toss_live"),
    ]
    toss = snapshot("toss:toss_live:" + "b" * 64, cash={"KRW": None})
    kis_entry, toss_entry = view(drafts, {"kis_live": snapshot(), "toss_live": toss})
    assert (kis_entry["account_mode"], toss_entry["account_mode"]) == (
        "kis_live",
        "toss_live",
    )
    # The shared group counts once in each account.
    assert kis_entry["open_buy_notional"] == toss_entry["open_buy_notional"] == "700000"
    assert kis_entry["cash_after_all"] == "4300000"
    assert toss_entry["cash"] is None
    assert toss_entry["cash_reason"] == "cash_unknown"
    assert toss_entry["cash_after_all"] is None


def test_one_account_with_two_currencies_gets_two_entries() -> None:
    drafts = [
        draft("a"),
        draft("b", market="us", currency="USD", limit_price="1.5", quantity="3"),
    ]
    krw, usd = view(drafts, {"kis_live": snapshot(cash={"KRW": "1", "USD": "100.25"})})
    assert (krw["currency"], usd["currency"]) == ("KRW", "USD")
    assert (usd["cash"], usd["open_buy_notional"], usd["cash_after_all"]) == (
        "100.25",
        "4.5",
        "95.75",
    )
    # Not clamped: the drafts exceed the cash.
    assert krw["cash_after_all"] == "-699999"


def test_a_real_zero_is_a_value() -> None:
    [entry] = view([draft("a")], {"kis_live": snapshot(cash={"KRW": "0"})})
    assert (entry["cash"], entry["cash_reason"]) == ("0", None)


@pytest.mark.parametrize(
    "stored",
    [
        None,
        snapshot(cash={}),
        snapshot(cash={"KRW": None}),
        snapshot(cash={"KRW": "NaN"}),
        snapshot(cash={"KRW": "-1"}),
        snapshot(cash={"KRW": "abc"}),
        snapshot("kis:kis_live:identity_unknown"),
        snapshot(reasons=("account_identity_unknown",)),
        snapshot(reasons=("cash_duplicate_currency",)),
        # Monday's snapshot: Tuesday and Wednesday have both begun since.
        snapshot(observed_at=datetime(2026, 12, 7, 7, 40, tzinfo=KST)),
        snapshot(observed_at=NOW - timedelta(days=90)),
    ],
)
def test_unknown_or_stale_cash_is_null_with_a_reason_never_zero(stored) -> None:
    [entry] = view([draft("a")], {"kis_live": stored})
    assert entry["cash"] is None
    assert entry["cash_reason"] == "cash_unknown"
    assert entry["cash_after_all"] is None
    assert entry["open_buy_notional"] == "700000"


def test_one_trading_day_old_is_still_current_over_a_weekend() -> None:
    friday = snapshot(observed_at=datetime(2026, 12, 4, 7, 40, tzinfo=KST))
    monday = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
    [entry] = view([draft("a")], {"kis_live": friday}, now=monday)
    assert entry["cash"] == "5000000"


def test_crypto_counts_calendar_days() -> None:
    upbit = draft("u", account_mode="upbit_live", market="upbit", session="crypto_24h")
    saturday = datetime(2026, 12, 12, 10, 0, tzinfo=KST)
    for age, expected in ((1, "5000000"), (2, None)):
        stored = snapshot(
            "upbit:upbit:" + "c" * 64, observed_at=saturday - timedelta(days=age)
        )
        [entry] = view([upbit], {"upbit_live": stored}, now=saturday)
        assert entry["cash"] == expected


def test_a_mock_account_has_no_stored_cash() -> None:
    [entry] = view([draft("a", account_mode="kis_mock")], {"kis_mock": None})
    assert (entry["cash"], entry["cash_reason"]) == (None, "cash_unknown")


def test_an_unsizable_draft_makes_the_total_unknown_not_smaller() -> None:
    drafts = [
        draft("a"),
        draft("b", limit_price=None),  # quantity only, no max_notional
    ]
    [entry] = view(drafts, {"kis_live": snapshot()})
    assert entry["open_buy_notional"] is None
    assert entry["open_buy_notional_reason"] == "notional_unknown"
    assert entry["cash_after_all"] is None


def test_the_product_keeps_every_digit() -> None:
    big = draft(
        "a",
        limit_price="123456789.123456789012",
        quantity="987654.123456789012345678",
    )
    [entry] = view([big], {"kis_live": snapshot()})
    # The default 28-digit context would round this product.
    assert (
        entry["open_buy_notional"] == "121932606846517.358451115365104102232056090136"
    )

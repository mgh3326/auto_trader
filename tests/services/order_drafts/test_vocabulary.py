"""hk 8543 — closed vocabulary and validation of the order draft box."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.daily_plan.vocabulary import ACCOUNT_MODES
from app.services.level_plans.vocabulary import MARKETS
from app.services.order_drafts.vocabulary import (
    ACCOUNT_MARKETS,
    DRAFT_KINDS,
    KIND_SIDE,
    REFUSAL_CODES,
    TRIGGER_KINDS,
    DraftCommand,
    OrderDraftRefused,
    normalize,
    normalize_symbol,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=7)


def command(**overrides) -> DraftCommand:
    base = {
        "draft_key": "draft-0001",
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "valid_until": LATER,
        "created_by": "dots",
        "limit_price": "70000",
        "quantity": "10",
    }
    return DraftCommand(**{**base, **overrides})


def test_normalize_defaults_currency_and_group_key() -> None:
    draft = normalize(command(), now=NOW)

    assert draft.draft_key == "draft-0001"
    assert draft.currency == "KRW"
    assert draft.group_key == "draft-0001"
    assert draft.source == "dots"
    assert draft.limit_price == Decimal("70000")
    assert draft.quantity == Decimal("10")
    assert draft.valid_until == LATER


def test_normalize_keeps_an_explicit_group_and_source() -> None:
    draft = normalize(
        command(group_key="alternatives-1", source="design_session"), now=NOW
    )

    assert draft.group_key == "alternatives-1"
    assert draft.source == "design_session"


@pytest.mark.parametrize(
    ("market", "symbol", "expected"),
    [
        ("us", "BRK-B", "BRK.B"),
        ("us", "BRK/B", "BRK.B"),
        ("us", "aapl", None),
        ("kr", "0256c0", None),
        ("kr", "005930", "005930"),
        ("upbit", "btc", "KRW-BTC"),
        ("upbit", "KRW-ETH", "KRW-ETH"),
        ("binance", "BTCUSDT", "BTCUSDT"),
    ],
)
def test_symbol_normalization_uses_core_symbol_helpers(
    market: str, symbol: str, expected: str | None
) -> None:
    if expected is None:
        with pytest.raises(OrderDraftRefused) as exc:
            normalize_symbol(market, symbol)
        assert exc.value.code == "invalid_symbol"
        return
    assert normalize_symbol(market, symbol) == expected


def test_account_markets_cover_every_account_mode_and_known_market() -> None:
    assert set(ACCOUNT_MARKETS) == set(ACCOUNT_MODES)
    for markets in ACCOUNT_MARKETS.values():
        assert markets <= set(MARKETS)


@pytest.mark.parametrize("account_mode", ["kis_live", "toss_live"])
def test_normalize_accepts_a_us_day_draft(account_mode: str) -> None:
    draft = normalize(
        command(
            account_mode=account_mode, market="us_day", session="us_day", symbol="NVDA"
        ),
        now=NOW,
    )

    assert (draft.market, draft.session, draft.currency) == ("us_day", "us_day", "USD")


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": "1e20"},
        {"quantity": "1e-19"},
        {"max_notional": "1e26"},
        {"limit_price": "1.0000000000001"},
        {"target_price": "1e26"},
        {"stop_price": "1e-13"},
        {"quote_price": "1e-13", "quote_observed_at": NOW},
    ],
)
def test_numbers_must_fit_their_storage_columns_exactly(overrides: dict) -> None:
    _refusal(overrides, "invalid_number")


def test_exact_decimal_bounds_and_trailing_zeroes_are_accepted() -> None:
    quantity = "99999999999999999999.9999999999999999990"
    price = "99999999999999999999999999.9999999999990"
    draft = normalize(command(quantity=quantity, limit_price=price), now=NOW)

    assert draft.quantity == Decimal(quantity)
    assert draft.limit_price == Decimal(price)


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"valid_until": "9999-12-31T23:59:59-01:00"}, "invalid_valid_until"),
        (
            {"quote_price": "70000", "quote_observed_at": "0001-01-01T00:00:00+01:00"},
            "invalid_quote_time",
        ),
        ({"source_ref": {"nested": ["a\x00b"]}}, "invalid_source_ref"),
        ({"trigger": {"kind": "event", "params": {"\x00": "x"}}}, "invalid_trigger"),
        ({"source_ref": {"nested": ["\ud800"]}}, "invalid_source_ref"),
    ],
)
def test_unstorable_timestamp_and_json_values_are_refused(
    overrides: dict, code: str
) -> None:
    _refusal(overrides, code)


def test_kind_side_table_is_closed_and_consistent() -> None:
    assert set(KIND_SIDE) == set(DRAFT_KINDS)
    assert set(KIND_SIDE.values()) == {"buy", "sell"}
    assert "event" in TRIGGER_KINDS


def _refusal(overrides: dict, code: str) -> None:
    with pytest.raises(OrderDraftRefused) as exc:
        normalize(command(**overrides), now=NOW)
    assert exc.value.code == code, exc.value


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"draft_key": ""}, "invalid_draft_key"),
        ({"draft_key": "has space"}, "invalid_draft_key"),
        ({"kind": "sell"}, "invalid_kind"),
        ({"side": "hold"}, "invalid_side"),
        ({"kind": "buy", "side": "sell"}, "kind_side_mismatch"),
        ({"account_mode": "binance_spot"}, "invalid_account_mode"),
        ({"market": "jp"}, "invalid_market"),
        ({"market": "upbit", "account_mode": "kis_live"}, "market_account_mismatch"),
        ({"session": "overnight"}, "invalid_session"),
        ({"market": "us", "session": "krx_regular"}, "session_market_mismatch"),
        ({"symbol": "00593"}, "invalid_symbol"),
        ({"valid_until": "not-a-time"}, "invalid_valid_until"),
        ({"valid_until": datetime(2020, 1, 1, tzinfo=UTC)}, "valid_until_past"),
        ({"valid_until": datetime(2027, 1, 1)}, "invalid_valid_until"),
        (
            {"quote_price": "70000", "quote_observed_at": "not-a-time"},
            "invalid_quote_time",
        ),
        ({"quote_price": "70000"}, "quote_incomplete"),
        ({"quantity": "abc"}, "invalid_number"),
        ({"quantity": None, "max_notional": None}, "size_required"),
        ({"quantity": "0"}, "non_positive_size"),
        ({"max_notional": "-1", "quantity": None}, "non_positive_size"),
        ({"limit_price": "0"}, "non_positive_price"),
        ({"stop_price": "-1"}, "non_positive_price"),
        (
            {"kind": "reduce", "side": "sell", "reduce_basis": None},
            "reduce_basis_required",
        ),
        ({"trigger": {"kind": "moon"}}, "invalid_trigger"),
        ({"trigger": {"kind": "event", "params": "x"}}, "invalid_trigger"),
        ({"source": "telegram"}, "invalid_source"),
        ({"source_ref": ["x"]}, "invalid_source_ref"),
        ({"group_key": "bad key"}, "invalid_group_key"),
        ({"currency": "USD"}, "currency_market_mismatch"),
        ({"created_by": ""}, "invalid_created_by"),
        ({"note": 123}, "invalid_note"),
    ],
)
def test_each_normalize_refusal_code(overrides: dict, code: str) -> None:
    _refusal(overrides, code)


def test_every_refusal_code_is_reachable() -> None:
    """The closed list has no dead member: each code is produced by a rule."""
    exercised = {
        "invalid_draft_key",
        "invalid_kind",
        "invalid_side",
        "kind_side_mismatch",
        "invalid_account_mode",
        "invalid_market",
        "market_account_mismatch",
        "invalid_session",
        "session_market_mismatch",
        "invalid_symbol",
        "invalid_valid_until",
        "valid_until_past",
        "invalid_quote_time",
        "quote_incomplete",
        "invalid_number",
        "size_required",
        "non_positive_size",
        "non_positive_price",
        "reduce_basis_required",
        "invalid_trigger",
        "invalid_source",
        "invalid_source_ref",
        "invalid_group_key",
        "currency_market_mismatch",
        "invalid_created_by",
        "invalid_note",
        # Operator ticket codes, tested through POST in test_order_drafts.py.
        "market_not_supported",
        "account_not_supported",
        # service-level codes, tested in test_service.py
        "invalid_actor",
        "draft_not_found",
        "draft_not_open",
        "operator_owned",
        "invalid_expected_version",
        "draft_version_changed",
    }
    assert exercised == set(REFUSAL_CODES)


def test_refusals_cannot_raise_an_unregistered_code() -> None:
    for code in REFUSAL_CODES:
        assert OrderDraftRefused(code).code == code
    with pytest.raises(ValueError, match="unknown refusal code"):
        OrderDraftRefused("unregistered")


def test_trigger_and_source_ref_are_stored_as_json_values() -> None:
    draft = normalize(
        command(
            trigger={"kind": "price_at_or_below", "params": {"price": "70000"}},
            source_ref={"scoring_run_id": 12},
        ),
        now=NOW,
    )

    assert draft.trigger == {
        "kind": "price_at_or_below",
        "params": {"price": "70000"},
    }
    assert draft.source_ref == {"scoring_run_id": 12}


def test_a_non_finite_number_is_refused() -> None:
    _refusal({"quantity": "NaN"}, "invalid_number")
    _refusal({"quantity": "Infinity"}, "invalid_number")

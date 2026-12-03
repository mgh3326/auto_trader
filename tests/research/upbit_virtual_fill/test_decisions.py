"""Decision file parsing refuses anything that is not an exact decimal (hk 7591)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from research.upbit_virtual_fill.decisions import (
    DecisionFileError,
    load_decisions,
    parse_decisions,
)

pytestmark = pytest.mark.unit

BUY = {
    "id": "b1",
    "market": "KRW-BTC",
    "side": "buy",
    "decided_at": "2026-11-30T01:00:00+00:00",
    "limit_price": "100",
    "quantity": "0.5",
    "available_krw": "1000000",
}
SELL = {
    "id": "s1",
    "market": "KRW-ETH",
    "side": "sell",
    "decided_at": "2026-11-30T01:00:00+09:00",
    "limit_price": "4000000",
    "quantity": "1",
    "holdings": {
        "quantity": "2",
        "confirmed_at": "2026-11-30T00:00:00+00:00",
        "source": "toss_snapshot",
    },
}


def payload(*items: dict) -> dict:
    return {"decisions": list(items)}


def test_valid_decisions_parse_with_exact_decimals_and_offsets() -> None:
    buy, sell = parse_decisions(payload(BUY, SELL))
    assert buy.limit_price == Decimal("100")
    assert buy.available_krw == Decimal("1000000")
    assert buy.decided_at == datetime(2026, 11, 30, 1, tzinfo=UTC)
    assert sell.available_krw is None
    assert sell.holdings is not None
    assert sell.holdings.quantity == Decimal("2")
    assert sell.holdings.source == "toss_snapshot"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("limit_price", 100.0, "decimal string"),
        ("quantity", 1, "decimal string"),
        ("limit_price", "abc", "not a decimal"),
        ("limit_price", "NaN", "not finite"),
        ("decided_at", "2026-11-30T01:00:00", "explicit offset"),
        ("decided_at", "yesterday", "ISO 8601"),
        ("market", "BTC", "KRW-BTC"),
        ("side", "hold", "buy or sell"),
    ],
)
def test_malformed_fields_are_refused_with_the_field_name(
    key: str, value: object, message: str
) -> None:
    bad = {**BUY, key: value}
    with pytest.raises(DecisionFileError, match=message):
        parse_decisions(payload(bad))


def test_buy_without_available_krw_is_refused() -> None:
    bad = {k: v for k, v in BUY.items() if k != "available_krw"}
    with pytest.raises(DecisionFileError, match="available_krw"):
        parse_decisions(payload(bad))


def test_duplicate_ids_and_bad_holdings_are_refused() -> None:
    with pytest.raises(DecisionFileError, match="duplicate"):
        parse_decisions(payload(BUY, BUY))
    bad_holdings = {**SELL, "holdings": {"quantity": "2", "confirmed_at": "x"}}
    with pytest.raises(DecisionFileError, match="holdings.source"):
        parse_decisions(payload(bad_holdings))


def test_top_level_shape_is_checked(tmp_path: Path) -> None:
    with pytest.raises(DecisionFileError, match="decisions list"):
        parse_decisions([BUY])
    broken = tmp_path / "bad.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(DecisionFileError, match="cannot read"):
        load_decisions(broken)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(payload(BUY)), encoding="utf-8")
    assert len(load_decisions(good)) == 1

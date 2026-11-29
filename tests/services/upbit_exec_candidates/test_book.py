"""Orderbook judgement: spread, depth bands, stale and unusable books (hk 7356)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.upbit_exec_candidates import book
from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates.public_book import parse_orderbook_body
from tests.services.upbit_exec_candidates._fixtures import NOW, book_row

pytestmark = pytest.mark.unit

DOC_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "upbit_orderbook"
    / "list_orderbooks_KRW-BTC_doc_example.json"
)


def test_tight_deep_book_is_executable_with_exact_decimals() -> None:
    row = book_row("KRW-AAA", bid="10000", ask="10001", size="1000")
    view = book.judge("KRW-AAA", row, NOW)
    assert view.best_bid == Decimal("10000")
    assert view.best_ask == Decimal("10001")
    assert view.spread_bp == Decimal("1.00")
    assert view.reasons == ()
    # Ten bp of 10000.5 reaches 9990.4995: levels 10000..9991 (10 levels x 1000).
    assert view.depth_krw["bid_10bp"] == sum(
        (Decimal(10000 - i) * 1000 for i in range(10)), Decimal(0)
    )
    assert view.depth_truncated["bid_25bp"] is True
    assert view.exchange_time == NOW.replace(microsecond=0)


def test_wide_spread_and_thin_depth_are_separate_reasons() -> None:
    row = book_row("KRW-AAA", bid="100", ask="101", size="1")
    view = book.judge("KRW-AAA", row, NOW)
    assert view.spread_bp > c.SPREAD_WIDE_BP
    assert view.reasons == (c.REASON_SPREAD_WIDE, c.REASON_DEPTH_THIN)


def test_book_older_than_skew_is_stale() -> None:
    row = book_row(
        "KRW-AAA",
        bid="10000",
        ask="10001",
        size="1000",
        timestamp=NOW - timedelta(seconds=30),
    )
    assert book.judge("KRW-AAA", row, NOW).reasons == (c.REASON_STALE_BOOK,)


def test_missing_timestamp_is_stale() -> None:
    row = book_row("KRW-AAA", bid="10000", ask="10001", size="1000")
    row.pop("timestamp")
    assert c.REASON_STALE_BOOK in book.judge("KRW-AAA", row, NOW).reasons


@pytest.mark.parametrize(
    ("mutate", "detail"),
    [
        (lambda row: row.update(orderbook_units=[]), "no_orderbook_units"),
        (
            lambda row: [u.update(bid_size="0") for u in row["orderbook_units"]],
            "empty_side",
        ),
        (
            lambda row: row["orderbook_units"][0].update(bid_price="20000"),
            "locked_or_crossed",
        ),
        (lambda row: row["orderbook_units"][0].update(ask_size="x"), "malformed_unit"),
    ],
)
def test_unusable_books_are_unavailable(mutate, detail) -> None:
    row = book_row("KRW-AAA", bid="10000", ask="10001", size="1000")
    mutate(row)
    view = book.judge("KRW-AAA", row, NOW)
    assert view.reasons == (c.REASON_BOOK_UNAVAILABLE,)
    assert view.detail == detail


def test_absent_market_is_unavailable() -> None:
    view = book.judge("KRW-AAA", None, NOW)
    assert view.reasons == (c.REASON_BOOK_UNAVAILABLE,)
    assert view.as_dict()["best_bid"] is None


def test_documented_response_decodes_exactly() -> None:
    rows = parse_orderbook_body(DOC_FIXTURE.read_bytes())
    received = book._exchange_time(rows[0]["timestamp"])
    view = book.judge("KRW-BTC", rows[0], received)
    assert view.best_bid == Decimal("148490000")
    assert view.best_ask == Decimal("148520000")
    # sizes keep every digit Upbit sent
    assert (
        json.loads(DOC_FIXTURE.read_text())[0]["orderbook_units"][0]["ask_size"]
        == 0.0134662
    )
    assert rows[0]["orderbook_units"][0]["ask_size"] == "0.0134662"
    assert view.spread_bp == Decimal("2.02")

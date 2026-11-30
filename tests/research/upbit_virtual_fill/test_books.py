"""Decision-time top-of-book sources (hk 7591)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from research.upbit_virtual_fill import contracts as c
from research.upbit_virtual_fill.books import (
    from_ns,
    recorder_books_at,
    to_ns,
    top_from_snapshot_row,
)

pytestmark = pytest.mark.unit

T = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)


def frame(received: str, *units: dict[str, str]) -> dict[str, object]:
    return {
        "market": "KRW-BTC",
        "received_at": received,
        "kind": "orderbook",
        "raw": {
            "type": "orderbook",
            "code": "KRW-BTC",
            "timestamp": 1796000000000,
            "orderbook_units": list(units),
        },
    }


def unit(ask: str, bid: str, ask_size: str, bid_size: str) -> dict[str, str]:
    return {
        "ask_price": ask,
        "bid_price": bid,
        "ask_size": ask_size,
        "bid_size": bid_size,
    }


def write_day(root: Path, records: list[dict[str, object]]) -> None:
    day = root / "upbit" / "2026-11-30"
    day.mkdir(parents=True, exist_ok=True)
    (day / "KRW-BTC.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )


def test_clock_conversion_round_trips_to_the_microsecond() -> None:
    assert from_ns(to_ns(T)) == T
    assert to_ns(T + timedelta(microseconds=1)) - to_ns(T) == 1000


def test_recorder_returns_latest_frame_at_or_before_each_instant(
    tmp_path: Path,
) -> None:
    write_day(
        tmp_path,
        [
            frame("2026-11-30T00:59:58.000000000Z", unit("99", "98", "2", "3")),
            frame("2026-11-30T00:59:59.500000000Z", unit("100", "99", "2", "3")),
            frame("2026-11-30T01:00:02.000000000Z", unit("500", "400", "9", "9")),
        ],
    )
    books, missing = recorder_books_at(
        tmp_path,
        "KRW-BTC",
        {
            "at_decision": T,
            "before_second_frame": T - timedelta(seconds=1, microseconds=500000),
        },
    )
    assert books["at_decision"] is not None
    assert books["at_decision"].best_ask == Decimal("100")
    assert books["at_decision"].ask_size == Decimal("2")
    assert books["at_decision"].bid_size == Decimal("3")
    assert books["at_decision"].observed_at == datetime(
        2026, 11, 30, 0, 59, 59, 500000, tzinfo=UTC
    )
    assert books["before_second_frame"].best_ask == Decimal("99")
    # A frame received after the instant is never used.
    assert books["at_decision"].best_ask != Decimal("500")
    assert "2026-11-29" in missing


def test_no_frame_before_the_instant_is_none_not_zero(tmp_path: Path) -> None:
    write_day(
        tmp_path, [frame("2026-11-30T01:00:05.000000000Z", unit("100", "99", "1", "1"))]
    )
    books, _ = recorder_books_at(tmp_path, "KRW-BTC", {"early": T})
    assert books["early"] is None


def test_unreadable_deeper_levels_keep_prices_but_leave_sizes_unknown(
    tmp_path: Path,
) -> None:
    # The second ask (98) is below the first (100): levels out of price order.
    write_day(
        tmp_path,
        [
            frame(
                "2026-11-30T00:59:59.000000000Z",
                unit("100", "99", "2", "2"),
                unit("98", "97", "1", "1"),
            )
        ],
    )
    books, _ = recorder_books_at(tmp_path, "KRW-BTC", {"at": T})
    top = books["at"]
    assert top is not None
    assert top.best_ask == Decimal("100")
    assert top.ask_size is None
    assert top.bid_size is None


def test_empty_instant_map_reads_nothing(tmp_path: Path) -> None:
    assert recorder_books_at(tmp_path, "KRW-BTC", {}) == ({}, [])


def test_snapshot_row_maps_top_prices_and_exchange_time_without_a_size() -> None:
    top = top_from_snapshot_row(
        {
            "best_bid": Decimal("99"),
            "best_ask": Decimal("100"),
            "book_received_at": T,
            "payload": {"book": {"exchange_time": "2026-11-30T00:59:59+00:00"}},
        }
    )
    assert top is not None
    assert top.source == c.SOURCE_SNAPSHOT
    assert top.best_ask == Decimal("100")
    assert top.ask_size is None
    assert top.bid_size is None
    assert top.exchange_time == datetime(2026, 11, 30, 0, 59, 59, tzinfo=UTC)


def test_snapshot_row_without_receipt_time_is_no_book() -> None:
    assert top_from_snapshot_row({"best_bid": None, "book_received_at": None}) is None


def _gap(at: str, kind: str = "gap") -> dict[str, object]:
    if kind == "refused":
        # The recorder emits "refused" for an orderbook record it cannot read.
        return {
            "market": "KRW-BTC",
            "received_at": at,
            "kind": "orderbook",
            "raw": {"type": "orderbook", "code": "KRW-BTC"},
        }
    return {"market": "KRW-BTC", "received_at": at, "kind": kind, "reason": "test"}


@pytest.mark.parametrize("kind", ["gap", "connected", "refused"])
def test_a_break_forgets_the_book_held_before_it(tmp_path: Path, kind: str) -> None:
    # The book at 00:59:59.5 was not observed during the break at 00:59:59.8,
    # so a decision at 01:00 must not use it.
    write_day(
        tmp_path,
        [
            frame("2026-11-30T00:59:59.500000000Z", unit("100", "99", "2", "3")),
            _gap("2026-11-30T00:59:59.800000000Z", kind),
        ],
    )
    books, _ = recorder_books_at(tmp_path, "KRW-BTC", {"during_break": T})
    assert books["during_break"] is None


def test_a_book_received_after_a_break_is_used_again(tmp_path: Path) -> None:
    write_day(
        tmp_path,
        [
            frame("2026-11-30T00:59:59.500000000Z", unit("100", "99", "2", "3")),
            _gap("2026-11-30T00:59:59.800000000Z"),
            frame("2026-11-30T00:59:59.900000000Z", unit("101", "100", "4", "5")),
        ],
    )
    books, _ = recorder_books_at(tmp_path, "KRW-BTC", {"after": T})
    assert books["after"] is not None
    assert books["after"].best_ask == Decimal("101")
    assert books["after"].ask_size == Decimal("4")

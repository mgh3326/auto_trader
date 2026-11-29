from __future__ import annotations

import gzip
from datetime import date
from decimal import Decimal

import pytest

from app.core.upbit_tick import UPBIT_KRW_TICK_TABLE, upbit_krw_tick
from research.upbit_book_replay.records import (
    RecordError,
    decode_line,
    iter_market,
    parse_time_ns,
)
from research.upbit_book_replay.ticks import TICK_TABLE, next_down, next_up, tick_at
from tests.research.upbit_book_replay.fixture import (
    ASKS,
    BIDS,
    at,
    book,
    lines,
    marker,
    trade,
)


def test_tick_table_equals_runtime_table() -> None:
    assert TICK_TABLE == UPBIT_KRW_TICK_TABLE
    for p in (
        "100",
        "999",
        "1000",
        "4999",
        "5000",
        "9995",
        "10000",
        "79951000",
        "2000000",
    ):
        assert tick_at(Decimal(p)) == upbit_krw_tick(Decimal(p))


@pytest.mark.parametrize(
    ("price", "up", "down"),
    [
        ("2999", "3000", "2998"),
        ("9995", "10000", "9990"),
        ("10000", "10010", "9995"),
        ("79951000", "79952000", "79950000"),
        ("1000", "1001", "999"),
    ],
)
def test_one_tick_moves_stay_on_grid(price: str, up: str, down: str) -> None:
    assert next_up(Decimal(price)) == Decimal(up)
    assert next_down(Decimal(price)) == Decimal(down)


def test_parse_time_nanoseconds_and_offsets() -> None:
    base = parse_time_ns("2026-11-17T00:00:00Z")
    assert parse_time_ns("2026-11-17T00:00:00.000000001Z") == base + 1
    assert parse_time_ns("2026-11-17T09:00:00.5+09:00") == base + 500_000_000
    with pytest.raises(RecordError):
        parse_time_ns("2026-11-17 00:00:00Z")


def test_decode_kinds_and_refusals() -> None:
    ev = decode_line(lines([book(0, BIDS, ASKS)])[0])
    assert ev.kind == "book" and ev.book.bid == 2999 and ev.book.ask == 3001
    asks, bids = ev.book.depth()
    assert [lvl.price for lvl in asks] == [3001, 3002, 3003]
    crossed = book(0, [(3001, 1)], [(3000, 1)])
    assert decode_line(lines([crossed])[0]).kind == "refused"
    other_market = book(0, BIDS, ASKS)
    other_market["market"] = "KRW-BTC"
    assert decode_line(lines([other_market])[0]).kind == "refused"
    t = decode_line(lines([trade(1, 3000, 2, "ASK", seq=7)])[0])
    assert t.kind == "trade" and t.trade.aggressor == "ASK" and t.trade.seq == 7
    assert decode_line(lines([marker(1, "gap")])[0]).kind == "gap"
    assert decode_line(lines([marker(1, "heartbeat")])[0]).kind == "other"
    with pytest.raises(RecordError):
        decode_line(b"[1, 2]")


def test_bad_depth_is_refused_only_when_used() -> None:
    rec = book(0, [(2999, 1), (3000, 1)], [(3001, 1), (3002, 1)])  # bids out of order
    ev = decode_line(lines([rec])[0])
    assert ev.kind == "book" and ev.book.depth() is None


def test_missing_day_is_a_gap_and_gz_is_read(tmp_path) -> None:
    d1 = tmp_path / "upbit" / "2026-11-17"
    d1.mkdir(parents=True)
    with gzip.open(d1 / "KRW-XRP.jsonl.gz", "wb") as fh:
        fh.writelines(lines([book(0, BIDS, ASKS), marker(1, "heartbeat")]))
    missing: list[str] = []
    evs = list(
        iter_market(
            tmp_path, "KRW-XRP", [date(2026, 11, 16), date(2026, 11, 17)], missing
        )
    )
    assert missing == ["2026-11-16"]
    assert [e.kind for e in evs] == ["gap", "book", "other"]
    assert evs[1].at == at(0)

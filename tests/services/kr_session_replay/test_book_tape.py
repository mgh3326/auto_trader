"""hk 7639: NXT books from the fillwire KIS book tape decide the replay's fills.

Every row is synthetic, built in the documented tape format: a JSON object
per line whose ``raw`` is a KIS H0NXASP0 frame laid out by the official
sample (columns pinned below).
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.kr_session_replay import book_tape
from app.services.kr_session_replay.book_tape import (
    BookRow,
    OtherRow,
    ResyncRow,
    RowRejected,
    parse_line,
    read_book_tape,
    tape_files,
)
from app.services.kr_session_replay.evaluator import evaluate
from app.services.kr_session_replay.fill_check import limit_check
from app.services.kr_session_replay.model import NTX
from app.services.kr_session_replay.report import build_report
from app.services.kr_session_replay.segments import KST, at_kst
from tests.services.kr_session_replay.fixtures import (
    DAY,
    DECISION,
    END,
    OFFICIAL_000660,
    daily_history,
    minutes_000660,
    plan,
)

pytestmark = pytest.mark.unit

D = Decimal
SYMBOL = "000660"

#: Column list of the official sample, verbatim:
#: https://github.com/koreainvestment/open-trading-api/blob/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/domestic_stock/asking_price_nxt/asking_price_nxt.py
SAMPLE_COLUMNS = [
    "MKSC_SHRN_ISCD",
    "BSOP_HOUR",
    "HOUR_CLS_CODE",
    *[f"ASKP{n}" for n in range(1, 11)],
    *[f"BIDP{n}" for n in range(1, 11)],
    *[f"ASKP_RSQN{n}" for n in range(1, 11)],
    *[f"BIDP_RSQN{n}" for n in range(1, 11)],
    "TOTAL_ASKP_RSQN",
    "TOTAL_BIDP_RSQN",
    "OVTM_TOTAL_ASKP_RSQN",
    "OVTM_TOTAL_BIDP_RSQN",
    "ANTC_CNPR",
    "ANTC_CNQN",
    "ANTC_VOL",
    "ANTC_CNTG_VRSS",
    "ANTC_CNTG_VRSS_SIGN",
    "ANTC_CNTG_PRDY_CTRT",
    "ACML_VOL",
    "TOTAL_ASKP_RSQN_ICDC",
    "TOTAL_BIDP_RSQN_ICDC",
    "OVTM_TOTAL_ASKP_ICDC",
    "OVTM_TOTAL_BIDP_ICDC",
    "STCK_DEAL_CLS_CODE",
    "KMID_PRC",
    "KMID_TOTAL_RSQN",
    "KMID_CLS_CODE",
    "NMID_PRC",
    "NMID_TOTAL_RSQN",
    "NMID_CLS_CODE",
]


def record(symbol: str, hour: str, asks, bids, **extra: str) -> list[str]:
    """One record by column name: the frame layout comes from the sample."""
    values = dict.fromkeys(SAMPLE_COLUMNS, "0")
    # "B" as in the documented example row: a non-numeric code must not be
    # read as a price.
    values.update(MKSC_SHRN_ISCD=symbol, BSOP_HOUR=hour, HOUR_CLS_CODE="B")
    for index, (price, size) in enumerate(asks, start=1):
        values[f"ASKP{index}"] = str(price)
        values[f"ASKP_RSQN{index}"] = str(size)
    for index, (price, size) in enumerate(bids, start=1):
        values[f"BIDP{index}"] = str(price)
        values[f"BIDP_RSQN{index}"] = str(size)
    values.update(extra)
    return [values[name] for name in SAMPLE_COLUMNS]


def utc_text(moment: datetime) -> str:
    """``received_at`` as the recorder writes it: UTC, nanoseconds, ``Z``."""
    utc = moment.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond:06d}123Z"


def book_line(
    clock: time,
    asks,
    bids,
    *,
    symbol: str = SYMBOL,
    venue: str = "NXT",
    tr: str = "H0NXASP0",
    fields: list[str] | None = None,
    day: date = DAY,
    raw: str | None = None,
) -> str:
    received = at_kst(day, clock)
    hour = received.astimezone(KST).strftime("%H%M%S")
    payload = fields or record(symbol, hour, asks, bids)
    return json.dumps(
        {
            "kind": "book",
            "received_at": utc_text(received),
            "session": "real",
            "market": "kr",
            "venue": venue,
            "tr": tr,
            "symbol": symbol,
            "provider_time": {"hour": hour},
            "raw": raw if raw is not None else f"0|{tr}|001|" + "^".join(payload),
        }
    )


def resync_line(clock: time, day: date = DAY) -> str:
    return json.dumps(
        {
            "kind": "resync",
            "received_at": utc_text(at_kst(day, clock)),
            "market": "kr",
            "reason": "reconnect",
        }
    )


def krx_line(clock: time, day: date = DAY) -> str:
    return book_line(
        clock, [(1_300_000, 5)], [(1_299_000, 5)], venue="KRX", tr="H0STASP0", day=day
    )


def write_tape(root: Path, lines: list[str], *, gz: bool = False) -> None:
    """Write rows into their UTC date folders, as the recorder does."""
    by_folder: dict[str, list[str]] = {}
    for line in lines:
        received = datetime.fromisoformat(json.loads(line)["received_at"])
        by_folder.setdefault(received.date().isoformat(), []).append(line)
    for folder, rows in by_folder.items():
        target = root / folder
        target.mkdir(parents=True, exist_ok=True)
        body = "".join(row + "\n" for row in rows)
        if gz:
            with gzip.open(target / "kr.jsonl.gz", "wt", encoding="utf-8") as handle:
                handle.write(body)
        else:
            (target / "kr.jsonl").write_text(body, encoding="utf-8")


# A book standing at the 16:30 decision (nothing fills on it) and the KRX
# book running to the close (coverage).
STANDING = book_line(time(16, 25), [(1_232_000, 5)], [(1_228_000, 5)])
CLOSE = krx_line(time(19, 59, 50))


def replay(root: Path, *, qty: int = 2):
    tapes = read_book_tape(root, DAY, [SYMBOL])
    return evaluate(
        plan(qty=qty), tapes[SYMBOL], [], decision_at=DECISION, session_end=END
    )


# ---- parser -----------------------------------------------------------------


def test_sample_layout_has_65_columns() -> None:
    assert len(SAMPLE_COLUMNS) == book_tape.FIELDS_PER_RECORD == 65
    assert SAMPLE_COLUMNS[3] == "ASKP1"
    assert SAMPLE_COLUMNS[13] == "BIDP1"
    assert SAMPLE_COLUMNS[23] == "ASKP_RSQN1"
    assert SAMPLE_COLUMNS[33] == "BIDP_RSQN1"


def test_book_row_reads_levels_sizes_and_both_clocks() -> None:
    line = book_line(
        time(16, 31, 5),
        asks=[(1_230_000, 3), (1_231_000, 7)],
        bids=[(1_229_000, 4)],
    )
    (row,) = parse_line(line)
    assert isinstance(row, BookRow)
    assert row.symbol == SYMBOL
    quote = row.quote
    assert quote.venue == NTX
    assert quote.provider_time == "163105"
    assert quote.received_at == at_kst(DAY, time(16, 31, 5))
    assert [(lvl.price, lvl.quantity) for lvl in quote.asks] == [
        (D(1_230_000), D(3)),
        (D(1_231_000), D(7)),
    ]
    assert [(lvl.price, lvl.quantity) for lvl in quote.bids] == [(D(1_229_000), D(4))]


def test_all_ten_levels_are_read_from_their_columns() -> None:
    asks = [(1_230_000 + 1_000 * n, n + 1) for n in range(10)]
    bids = [(1_229_000 - 1_000 * n, n + 11) for n in range(10)]
    (row,) = parse_line(book_line(time(16, 31), asks, bids))
    assert [(int(lvl.price), int(lvl.quantity)) for lvl in row.quote.asks] == asks
    assert [(int(lvl.price), int(lvl.quantity)) for lvl in row.quote.bids] == bids
    assert row.hour_class == "B"


def test_trailing_columns_do_not_move_the_book() -> None:
    fields = record(
        SYMBOL, "163105", [(1_230_000, 3)], [(1_229_000, 4)], ANTC_CNPR="999999"
    )
    (row,) = parse_line(book_line(time(16, 31, 5), (), (), fields=fields))
    assert row.quote.asks[0].price == D(1_230_000)


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        (book_line(time(16, 31), (), (), fields=["0"] * 64), "field_count"),
        (
            book_line(
                time(16, 31),
                (),
                (),
                fields=record("005930", "163100", [(1, 1)], [(1, 1)]),
            ),
            "symbol_mismatch",
        ),
        (book_line(time(16, 31), [(1, 1)], [(1, 1)], tr="H0STASP0"), "tr_mismatch"),
        (book_line(time(16, 31), (), (), raw="1|H0NXASP0|001|xx"), "encrypted_frame"),
        (
            book_line(
                time(16, 31),
                (),
                (),
                fields=record(SYMBOL, "163100", [("12a", 1)], [(1, 1)]),
            ),
            "bad_number",
        ),
        ("not json", "not_json"),
        ('{"kind": "trade"}', "unknown_kind"),
    ],
)
def test_unusable_lines_are_rejected_not_realigned(line: str, reason: str) -> None:
    with pytest.raises(RowRejected) as caught:
        parse_line(line)
    assert caught.value.reason == reason


def test_krx_rows_count_for_coverage_only_and_resync_is_a_marker() -> None:
    (krx,) = parse_line(krx_line(time(17, 0)))
    assert isinstance(krx, OtherRow)
    (resync,) = parse_line(resync_line(time(17, 0)))
    assert isinstance(resync, ResyncRow)
    assert resync.symbol is None


def test_kst_session_spans_two_utc_folders(tmp_path: Path) -> None:
    # 08:10 KST is 23:10 UTC of the day before; 23:00 KST the day before is not
    # this session.
    early = book_line(time(8, 10), [(1_230_000, 1)], [(1_229_000, 1)])
    prior = book_line(
        time(23, 0), [(1_100_000, 1)], [(1_099_000, 1)], day=DAY - timedelta(days=1)
    )
    write_tape(tmp_path, [prior, early], gz=True)
    write_tape(tmp_path, [STANDING, CLOSE])
    files = tape_files(tmp_path, DAY)
    assert [path.parent.name for path in files] == ["2026-11-29", "2026-11-30"]
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    assert [quote.provider_time for quote in tape.quotes] == ["081000", "162500"]
    assert tape.covered_until == at_kst(DAY, time(19, 59, 50))


def test_plain_file_is_read_over_the_compressed_one(tmp_path: Path) -> None:
    write_tape(tmp_path, [STANDING], gz=True)
    write_tape(tmp_path, [STANDING, CLOSE])
    (only,) = tape_files(tmp_path, DAY)
    assert only.name == "kr.jsonl"


def test_missing_tape_is_undeterminable(tmp_path: Path) -> None:
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    assert tape.status == "none"
    result = evaluate(plan(), tape, [], decision_at=DECISION, session_end=END)
    assert result["outcome"] == "undeterminable"
    assert result["outcome_reason"] == "no_book_tape_file"


# ---- the brief's six cases --------------------------------------------------


def test_fillable_records_the_book_time(tmp_path: Path) -> None:
    write_tape(
        tmp_path,
        [
            STANDING,
            book_line(
                time(16, 41, 7), [(1_229_000, 1), (1_230_000, 4)], [(1_228_000, 5)]
            ),
            book_line(time(19, 40), [(1_251_000, 3)], [(1_250_000, 5)]),
            CLOSE,
        ],
    )
    result = replay(tmp_path)
    entry = result["entry"]
    assert entry["status"] == "fillable"
    assert entry["book_time"] == "2026-11-30T16:41:07+09:00"
    assert entry["fill"]["price"] == "1229500"
    assert result["outcome"] == "executable"


def test_price_short_is_not_fillable_with_the_closest_book(tmp_path: Path) -> None:
    write_tape(
        tmp_path,
        [
            STANDING,
            book_line(time(16, 41), [(1_231_000, 9)], [(1_229_000, 5)]),
            book_line(time(17, 0), [(1_233_000, 9)], [(1_229_000, 5)]),
            CLOSE,
        ],
    )
    result = replay(tmp_path)
    assert result["outcome"] == "not_fillable"
    assert result["entry"]["reason"] == "price_never_within_limit"
    closest = result["entry"]["closest_book"]
    assert closest["received_at"] == "2026-11-30T16:41:00+09:00"
    assert closest["best_price"] == "1231000"


def test_size_short_is_not_fillable(tmp_path: Path) -> None:
    write_tape(
        tmp_path,
        [
            STANDING,
            book_line(time(16, 41), [(1_230_000, 1), (1_231_000, 9)], [(1_229_000, 5)]),
            CLOSE,
        ],
    )
    result = replay(tmp_path, qty=2)
    assert result["outcome"] == "not_fillable"
    assert result["entry"]["reason"] == "size_short_within_limit"
    assert result["entry"]["closest_book"]["size_within_limit"] == "1"


def test_no_rows_for_the_symbol_is_undeterminable(tmp_path: Path) -> None:
    other = book_line(time(16, 41), [(50_000, 9)], [(49_900, 9)], symbol="005930")
    write_tape(tmp_path, [krx_line(time(16, 41)), other, CLOSE])
    result = replay(tmp_path)
    assert result["outcome"] == "undeterminable"
    assert result["outcome_reason"] == "no_nxt_book_in_window"
    assert result["outcome"] != "not_fillable"


def test_resync_gap_is_undeterminable(tmp_path: Path) -> None:
    write_tape(
        tmp_path,
        [
            STANDING,
            book_line(time(16, 41), [(1_231_000, 9)], [(1_229_000, 5)]),
            resync_line(time(17, 30)),
            book_line(time(17, 45), [(1_231_000, 9)], [(1_229_000, 5)]),
            CLOSE,
        ],
    )
    result = replay(tmp_path)
    assert result["outcome"] == "undeterminable"
    assert result["outcome_reason"] == "resync_gap_in_window"


def test_row_received_after_decision_is_not_the_decision_book(tmp_path: Path) -> None:
    after = book_line(time(16, 31), [(1_230_000, 5)], [(1_229_000, 5)])
    write_tape(tmp_path, [STANDING, after, CLOSE])
    tapes = read_book_tape(tmp_path, DAY, [SYMBOL])
    report = build_report(
        day=DAY,
        decision_at=DECISION,
        generated_at=at_kst(DAY, time(21, 0)),
        trading_day=True,
        symbols=(SYMBOL,),
        minutes={SYMBOL: minutes_000660()},
        daily={SYMBOL: daily_history()},
        official={SYMBOL: OFFICIAL_000660},
        eligibility={SYMBOL: True},
        tapes=tapes,
    )
    (entry,) = report["symbols"]
    seen = entry["data_readiness"]["nxt_book_at_decision"]
    # The 16:31 book was received after the 16:30 decision: not seen then.
    assert seen["received_at"] == "2026-11-30T16:25:00+09:00"
    assert seen["best_ask"] == "1232000"
    assert entry["data_readiness"]["nxt_quote_tape"]["status"] == "available"
    # It is used only for the fill check after the decision.
    result = evaluate(
        plan(limit=1_230_000), tapes[SYMBOL], [], decision_at=DECISION, session_end=END
    )
    assert result["entry"]["book_received_at"] == "2026-11-30T16:31:00+09:00"


def test_sell_limit_is_symmetric_on_bids(tmp_path: Path) -> None:
    write_tape(
        tmp_path,
        [
            STANDING,
            book_line(time(17, 0), [(1_260_000, 9)], [(1_250_000, 1), (1_249_000, 9)]),
            book_line(time(18, 0), [(1_260_000, 9)], [(1_251_000, 1), (1_250_000, 1)]),
            CLOSE,
        ],
    )
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    kwargs = {
        "side": "sell",
        "after": DECISION,
        "before": END,
        "standing_from": at_kst(DAY, time(15, 40)),
        "session_complete": True,
    }
    filled = limit_check(tape, limit=D(1_250_000), quantity=D(2), **kwargs)
    assert filled.status == "fillable"
    assert filled.fill is not None
    assert filled.fill.at == at_kst(DAY, time(18, 0))
    assert filled.fill.price == D(1_250_500)
    short = limit_check(tape, limit=D(1_250_000), quantity=D(3), **kwargs)
    assert (short.status, short.reason) == ("not_fillable", "size_short_within_limit")
    priced = limit_check(tape, limit=D(1_252_000), quantity=D(1), **kwargs)
    assert (priced.status, priced.reason) == (
        "not_fillable",
        "price_never_within_limit",
    )


def test_cli_reads_the_book_tape_dir(tmp_path: Path, monkeypatch, capsys) -> None:
    from scripts import kr_session_replay as cli

    async def fake_collect(url, symbols, day, decision_at):
        return {
            "minutes": {SYMBOL: minutes_000660()},
            "daily": {SYMBOL: daily_history()},
            "official": {SYMBOL: OFFICIAL_000660},
            "eligibility": dict.fromkeys(symbols, True),
            "tapes": {},
        }

    monkeypatch.setattr(cli, "collect", fake_collect)
    monkeypatch.setenv("REPLAY_TEST_URL", "postgresql+asyncpg://reader@example/db")
    base = ["--date", "2026-11-30", "--symbols", SYMBOL]
    base += ["--database-url-env", "REPLAY_TEST_URL"]
    assert cli.main([*base, "--book-tape-dir", str(tmp_path / "missing")]) == 2
    assert "is not a directory" in capsys.readouterr().err
    write_tape(tmp_path, [STANDING, CLOSE])
    out = tmp_path / "report.json"
    assert cli.main([*base, "--book-tape-dir", str(tmp_path), "--out", str(out)]) == 0
    tape = json.loads(out.read_text())["symbols"][0]["data_readiness"]["nxt_quote_tape"]
    assert tape["status"] == "available"
    assert tape["quotes"] == 1
    assert cli.main([*base, "--book-tape-dir", str(tmp_path), "--out", str(out)]) == 2


# ---- live 62-column frames (fillwire hk 7646) --------------------------------

LIVE_ASKS = [
    1259000, 1260000, 1261000, 1262000, 1263000,
    1264000, 1265000, 1266000, 1268000, 1270000,
]  # fmt: skip
LIVE_BIDS = [
    1250000, 1249000, 1248000, 1247000, 1246000,
    1245000, 1244000, 1243000, 1242000, 1240000,
]  # fmt: skip
LIVE_ASK_SIZES = [80, 23, 70, 12, 37, 122, 25, 1, 64, 5]
LIVE_BID_SIZES = [348, 136, 1, 1, 412, 451, 1000, 105, 296, 153]


def live_fields(
    asks=LIVE_ASKS, bids=LIVE_BIDS, ask_sizes=LIVE_ASK_SIZES, bid_sizes=LIVE_BID_SIZES
) -> list[str]:
    """The 000660 08:00:01 frame from the 2026-12-01 tape, 62 columns.

    Columns 0-44 as reported; the 17 trailing columns are not read (zeros here).
    """
    head = ["000660", "080001", "0"]
    body = [*asks, *bids, *ask_sizes, *bid_sizes, sum(ask_sizes), sum(bid_sizes)]
    fields = head + [str(value) for value in body] + ["0"] * 17
    assert len(fields) == book_tape.LIVE_FIELDS_PER_RECORD == 62
    return fields


def frame_error_line(clock: time, fields: list[str], *, day: date = DAY) -> str:
    """A live NXT frame as the recorder wrote it before fillwire hk 7646."""
    return json.dumps(
        {
            "kind": "frame_error",
            "received_at": utc_text(at_kst(day, clock)),
            "market": "kr",
            "venue": "NXT",
            "tr": "H0NXASP0",
            "raw": "0|H0NXASP0|001|" + "^".join(fields),
            "reason": "H0NXASP0: 62 fields per record, want 65",
        }
    )


def test_live_62_column_frame_reads_best_levels() -> None:
    fields = live_fields()
    # The layout is pinned by the totals: total ask/bid = the 10 sizes' sums.
    assert fields[43:45] == ["439", "2903"]
    for line in (
        frame_error_line(time(8, 0, 1), fields),
        book_line(time(8, 0, 1), (), (), fields=fields),
    ):
        (row,) = parse_line(line)
        assert isinstance(row, BookRow)
        assert row.symbol == "000660"
        assert row.quote.provider_time == "080001"
        best_ask, best_bid = row.quote.asks[0], row.quote.bids[0]
        assert (best_ask.price, best_ask.quantity) == (D(1_259_000), D(80))
        assert (best_bid.price, best_bid.quantity) == (D(1_250_000), D(348))
        assert row.quote.asks[-1].price == D(1_270_000)
        assert row.quote.bids[-1].price == D(1_240_000)


def test_all_zero_price_frame_is_not_a_book() -> None:
    zeros = live_fields(asks=[0] * 10, bids=[0] * 10)
    (row,) = parse_line(frame_error_line(time(7, 59, 58), zeros))
    assert isinstance(row, OtherRow)


@pytest.mark.parametrize("width", [61, 63, 64, 66])
def test_other_field_counts_are_still_rejected(width: int) -> None:
    fields = (live_fields() + ["0"] * 10)[:width]
    with pytest.raises(RowRejected) as caught:
        parse_line(frame_error_line(time(8, 0, 1), fields))
    assert caught.value.reason == "field_count"


def test_frame_error_rows_decide_fills(tmp_path: Path) -> None:
    standing = live_fields(asks=[1_232_000] * 10, bids=[1_228_000] * 10)
    standing[1] = "162500"
    filling = live_fields(
        asks=[1_229_000, 1_230_000, *[1_240_000] * 8],
        bids=[1_228_000] * 10,
        ask_sizes=[1, 4, *[1] * 8],
    )
    filling[1] = "164107"
    exiting = live_fields(asks=[1_251_000] * 10, bids=[1_250_000] * 10)
    exiting[1] = "194000"
    write_tape(
        tmp_path,
        [
            frame_error_line(time(16, 25), [SYMBOL, *standing[1:]]),
            frame_error_line(time(16, 41, 7), [SYMBOL, *filling[1:]]),
            frame_error_line(time(19, 40), [SYMBOL, *exiting[1:]]),
            CLOSE,
        ],
    )
    result = replay(tmp_path)
    assert result["entry"]["status"] == "fillable"
    assert result["entry"]["book_time"] == "2026-11-30T16:41:07+09:00"
    assert result["entry"]["fill"]["price"] == "1229500"
    assert result["outcome"] == "executable"

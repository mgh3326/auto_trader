import json
from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.kr_session_replay.exec_compare import (
    Entry,
    arm_prices,
    outcome,
    replay,
)
from app.services.kr_session_replay.segments import at_kst, kst
from scripts import exec_compare_kr_report as cli
from scripts.exec_compare_kr_report import aggregate
from tests.services.kr_session_replay.test_book_tape import (
    DAY,
    SYMBOL,
    book_line,
    krx_line,
    record,
    resync_line,
    write_tape,
)

pytestmark = pytest.mark.unit
D = Decimal


def test_pair_prices_share_one_plan_and_respect_cap():
    start = at_kst(DAY, time(16))
    entry = Entry(1, SYMBOL, D(100), D(105), start, start + timedelta(minutes=1))
    assert arm_prices(entry, D(103)) == (D(100), D(103))
    assert arm_prices(entry, D(106)) == (D(100), D(105))


def at_receipt(line: str, stamp: datetime) -> str:
    row = json.loads(line)
    row["received_at"] = stamp.isoformat()
    return json.dumps(row)


@pytest.mark.parametrize("gap", [False, True])
def test_nxt_tape_replays_arms_and_preserves_unknown(tmp_path, gap):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    lines = [at_receipt(book_line(time(16), [(103, 1)], [(99, 1)]), start)]
    if gap:
        lines.append(resync_line(time(16, 2)))
    lines.append(at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), end))
    write_tape(tmp_path, lines)
    ask, ((p_price, p), (m_price, m)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    if gap:
        assert (ask, p_price, m_price) == (None, None, None)
        assert m.status == "undeterminable"
    else:
        assert (ask, p_price, m_price) == (D(103), D(100), D(103))
        assert m.status == "fillable"
        assert m.fill.at == start
        assert m.fill.price == D(103)
    assert p.status == ("undeterminable" if gap else "not_fillable")
    groups = aggregate([{"venue": "nxt_after", "arm": "passive", "status": p.status}])
    assert groups[0]["unfilled"] == int(not gap)
    assert groups[0]["fill_rate"] == (None if gap else 0)


def test_replay_cli_cannot_confirm_and_tape_is_offline(tmp_path, capsys):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), end),
        ],
    )
    plan = tmp_path / "plan.json"

    plan.write_text(
        json.dumps(
            {
                "plan_id": 1,
                "symbol": SYMBOL,
                "price": "100",
                "upper": "105",
                "decided_at": (start + timedelta(microseconds=1)).isoformat(),
                "expires_at": end.isoformat(),
            }
        )
    )
    args = [
        "--replay",
        "--session",
        "nxt_after",
        "--plan",
        str(plan),
        "--tape-root",
        str(tmp_path),
    ]
    with pytest.raises(SystemExit, match="2"):
        cli.main([*args, "--confirm"])
    assert cli.main(args) == 0
    assert [
        json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()
    ] == [
        "not_fillable",
        "fillable",
    ]


@pytest.mark.asyncio
async def test_replay_report_omits_drift_when_earlier_fill_price_is_unknown(
    monkeypatch,
):
    from contextlib import asynccontextmanager

    from app.core import db as db_module
    from app.services.kr_session_replay import reader
    from app.services.market_events import session_calendar
    from scripts.exec_compare_kr_report import read_rows

    start = at_kst(DAY, time(16))
    close = at_kst(DAY, time(20))

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(db_module, "AsyncSessionLocal", session)
    monkeypatch.setattr(
        reader,
        "minute_bars",
        AsyncMock(
            return_value={
                SYMBOL: [
                    SimpleNamespace(
                        venue="NTX", start=close - timedelta(minutes=1), close=D(110)
                    ),
                ]
            }
        ),
    )
    monkeypatch.setattr(session_calendar, "next_trading_session", lambda *_: None)
    row = {
        "symbol": SYMBOL,
        "status": "fillable",
        "decided_at": start.isoformat(),
        "closes_at": close.isoformat(),
        "decision_price": "101",
        "fill_at": start.isoformat(),
        "fill_price": "102",
        "unobserved_before_fill": True,
    }
    rows = await read_rows([row])
    assert rows[0]["status"] == "fillable"
    assert rows[0]["drift_close"] is None


@pytest.mark.parametrize(
    "malformation", ["width_alias", "singleton_count", "torn", "bad_clock"]
)
def test_unreadable_nxt_line_preserves_market_wide_gap(tmp_path, malformation):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    first = record("005930", "160200", [(103, 1)], [(99, 1)])
    second = record(SYMBOL, "160200", [(103, 1)], [(99, 1)])
    first[3] = "bad"
    if malformation == "width_alias":
        damaged = book_line(
            time(16, 2),
            (),
            (),
            symbol="005930",
            raw="0|H0NXASP0|002|" + "^".join((first + second)[:-6]),
        )
    elif malformation == "singleton_count":
        damaged = book_line(
            time(16, 2),
            (),
            (),
            symbol="005930",
            raw="0|H0NXASP0|001|" + "^".join(first + second),
        )
    elif malformation == "torn":
        damaged = '{"kind":"book",'
    else:
        payload = json.loads(
            book_line(time(16, 2), [(103, 1)], [(99, 1)], symbol="005930")
        )
        payload["received_at"] = "bad clock"
        damaged = json.dumps(payload)
    directory = tmp_path / start.date().isoformat()
    directory.mkdir()
    (directory / "kr.jsonl").write_text(
        "\n".join(
            [
                book_line(time(16), [(103, 1)], [(99, 1)]),
                damaged,
                book_line(time(16, 4, 30), [(103, 1)], [(99, 1)]),
                "",
            ]
        )
    )
    tape = cli.comparison_tape(tmp_path, DAY, SYMBOL)
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        tape,
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    assert (passive.status, marketable.status) == ("undeterminable", "undeterminable")


@pytest.mark.parametrize(
    "envelope",
    [
        "missing_venue",
        "wrong_tr",
        "wrong_venue",
        "no_identifiers",
        "unknown_identifiers",
        "wrong_market",
        "wrong_kind",
        "scoped_resync_with_book_identifiers",
        "late_resync_with_book_header",
        "krx",
    ],
)
def test_nxt_identity_uncertainty_does_not_supply_coverage(tmp_path, envelope):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    payload = json.loads(book_line(time(16, 2), [(99, 1)], [(98, 1)]))
    if envelope == "missing_venue":
        del payload["venue"]
        payload["raw"] = "0|H0NXASP0|001|truncated"
    elif envelope == "wrong_tr":
        payload["tr"] = "H0STASP0"
    elif envelope == "wrong_venue":
        payload["venue"] = "KRX"
    elif envelope == "no_identifiers":
        for key in ("venue", "tr", "raw"):
            del payload[key]
    elif envelope == "unknown_identifiers":
        payload.update(venue="broken", tr="broken", raw="broken")
    elif envelope == "wrong_market":
        payload["market"] = "us"
    elif envelope == "wrong_kind":
        payload["kind"] = "trade"
    elif envelope == "scoped_resync_with_book_identifiers":
        payload.update(kind="resync", symbol="005930", reason="reconnect")
        del payload["raw"]
    elif envelope == "late_resync_with_book_header":
        payload = json.loads(book_line(time(16, 6), [(99, 1)], [(98, 1)]))
        payload.update(kind="resync", symbol=None, reason="reconnect")
    else:
        payload = json.loads(krx_line(time(16, 2)))
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            json.dumps(payload),
            at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), end),
        ],
    )
    tape = cli.comparison_tape(tmp_path, DAY, SYMBOL)
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(microseconds=1), end),
        tape,
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    unaffected = envelope in ("krx", "late_resync_with_book_header")
    assert marketable.status == ("fillable" if unaffected else "undeterminable")
    assert passive.status == ("not_fillable" if unaffected else "undeterminable")
    group = aggregate(
        [{"venue": "nxt_after", "arm": "passive", "status": passive.status}]
    )[0]
    assert group["unfilled"] == int(unaffected)


def test_nxt_metrics_use_matching_minutes_and_leave_unknown_cost_empty():
    close = at_kst(DAY, time(20))
    fill = close - timedelta(minutes=7)
    bars = [
        SimpleNamespace(venue="NTX", start=fill + timedelta(minutes=5), close=D(104)),
        SimpleNamespace(venue="KRX", start=close - timedelta(minutes=1), close=D(999)),
        SimpleNamespace(venue="NTX", start=close - timedelta(minutes=1), close=D(107)),
    ]
    values = {
        "decision_price": D(100),
        "bars": bars,
        "closes_at": close,
        "next_close": D(110),
    }
    filled = outcome(status="fillable", fill_at=fill, fill_price=D(102), **values)
    assert (filled["drift_5m"], filled["drift_30m"], filled["drift_close"]) == (
        2,
        None,
        5,
    )
    missed = outcome(status="not_fillable", fill_at=None, fill_price=None, **values)
    assert (missed["missed_close"], missed["missed_d1"]) == (7, 10)
    unknown = outcome(status="undeterminable", fill_at=None, fill_price=None, **values)
    assert all(value is None for value in unknown.values())


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "broken"])
def test_unverified_krx_tail_cannot_certify_nxt_window(tmp_path, missing):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    tail = json.loads(krx_line(time(16, 4, 30)))
    if missing:
        del tail["tr"]
        del tail["raw"]
    else:
        tail.update(tr="broken", raw="broken")
    write_tape(tmp_path, [book_line(time(16), [(103, 1)], [(99, 1)]), json.dumps(tail)])
    _, ((_, passive), _) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    assert passive.status == "undeterminable"
    groups = aggregate(
        [{"venue": "nxt_after", "arm": "passive", "status": passive.status}]
    )
    assert groups[0]["unfilled"] == 0


@pytest.mark.parametrize("restored", [False, True])
def test_cleared_nxt_book_replaces_the_standing_liquidity(tmp_path, restored):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    lines = [
        book_line(time(16), [(103, 1)], [(99, 1)]),
        book_line(time(16, 0, 5), (), ()),
    ]
    if restored:
        lines.append(book_line(time(16, 0, 6), [(104, 1)], [(99, 1)]))
    write_tape(tmp_path, [*lines, krx_line(time(16, 4, 30))])
    ask, (_, (_, marketable)) = replay(
        Entry(
            1, SYMBOL, D(100), D(105), start + timedelta(seconds=6, microseconds=1), end
        ),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    assert ask == (D(104) if restored else None)
    assert marketable.status == ("fillable" if restored else "undeterminable")


@pytest.mark.parametrize("truncated", [True, False], ids=["truncated", "complete"])
def test_krx_frame_does_not_extend_comparison_end_coverage(tmp_path, truncated):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    tail = json.loads(krx_line(time(16, 4, 30)))
    if truncated:
        tail.update(kind="frame_error", raw="0|H0STASP0|001|000660")
    write_tape(tmp_path, [book_line(time(16), [(103, 1)], [(99, 1)]), json.dumps(tail)])
    _, ((_, passive), _) = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(microseconds=1), end),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=end + timedelta(minutes=10),
        observed_at=end,
    )
    assert passive.status == "undeterminable"
    assert (
        aggregate([{"venue": "nxt_after", "arm": "passive", "status": passive.status}])[
            0
        ]["unfilled"]
        == 0
    )


def test_comparison_keeps_nanoseconds_around_decision_and_expiry(tmp_path):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)

    def nanos(clock, stamp, ask):
        row = json.loads(book_line(clock, [(ask, 1)], [(98, 1)]))
        row["received_at"] = f"{start.date().isoformat()}T{stamp}+00:00"
        return json.dumps(row)

    write_tape(
        tmp_path,
        [
            nanos(time(15, 59, 59), "06:59:59.999999123", 99),
            nanos(time(16), "07:00:00.000000123", 103),
            nanos(time(16, 4, 59), "07:04:59.999999999", 99),
        ],
    )
    tape = cli.comparison_tape(tmp_path, DAY, SYMBOL)
    options = {
        "opens_at": start - timedelta(minutes=20),
        "closes_at": end + timedelta(minutes=10),
        "observed_at": end,
    }
    ask, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end), tape, **options
    )
    assert (ask, passive.status, marketable.status) == (D(99), "fillable", "fillable")
    assert passive.fill.at == start
    _, ((_, later), _) = replay(
        Entry(2, SYMBOL, D(100), D(105), start + timedelta(seconds=1), end),
        tape,
        **options,
    )
    assert later.status == "fillable"
    assert later.fill.at.isoformat().endswith("04:59.999999999+00:00")


@pytest.mark.parametrize(
    ("quote_clock", "expires_clock"),
    [(time(8), time(8, 5)), (time(8, 40), time(8, 50))],
)
def test_afternoon_book_cannot_certify_morning_coverage(
    tmp_path, quote_clock, expires_clock
):
    morning = at_kst(DAY, quote_clock)
    expiry = at_kst(DAY, expires_clock)
    close = at_kst(DAY, time(8, 50))
    decision = morning + timedelta(seconds=1)
    write_tape(
        tmp_path,
        [
            book_line(quote_clock, [(103, 1)], [(99, 1)]),
            book_line(time(15, 40), [(103, 1)], [(99, 1)]),
        ],
    )
    ask, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), decision, expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=at_kst(DAY, time(8)),
        closes_at=close,
        observed_at=close,
    )
    assert ask == D(103)
    assert (passive.status, marketable.status) == ("undeterminable", "fillable")
    assert (
        aggregate([{"venue": "nxt_pre", "arm": "passive", "status": passive.status}])[
            0
        ]["unfilled"]
        == 0
    )


@pytest.mark.parametrize(
    "tail", ["early", "at_expiry", "after_expiry", "other_symbol", "rejected", "resync"]
)
def test_comparison_only_certifies_the_observed_expiry(tmp_path, tail):
    from pandas import Timedelta, Timestamp

    start = at_kst(DAY, time(8))
    decision = start + timedelta(seconds=1)
    expiry = at_kst(DAY, time(8, 5))
    close = at_kst(DAY, time(8, 50))
    tail_at = Timestamp(expiry)
    if tail == "early":
        tail_at -= Timedelta(nanoseconds=1)
    elif tail == "after_expiry":
        tail_at += Timedelta(nanoseconds=1)
    tail_line = book_line(
        time(8, 5),
        [(99 if tail == "after_expiry" else 103, 1)],
        [(98, 1)],
        symbol="005930" if tail == "other_symbol" else SYMBOL,
    )
    rows = [book_line(time(8), [(103, 1)], [(99, 1)])]
    if tail in ("rejected", "rejected_other_symbol"):
        raw_line = json.loads(
            book_line(
                time(8, 3),
                [(103, 1)],
                [(99, 1)],
                symbol="005930" if tail == "rejected_other_symbol" else SYMBOL,
            )
        )
        if tail == "rejected":
            raw_line["raw"] = raw_line["raw"].rsplit("^", 1)[0]
        else:
            raw_line["kind"] = "trade"
        rows.append(json.dumps(raw_line))
    elif tail == "resync":
        rows.append(resync_line(time(8, 3)))
    elif tail == "other_session_gap":
        rows.append(resync_line(time(15, 40)))
    rows.append(at_receipt(tail_line, tail_at))
    write_tape(tmp_path, rows)
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), decision, expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=close,
        observed_at=close,
    )
    assert passive.status == (
        "not_fillable"
        if tail
        in ("at_expiry", "after_expiry", "rejected_other_symbol", "other_session_gap")
        else "undeterminable"
    )
    assert marketable.status == (
        "undeterminable" if tail in ("rejected", "resync") else "fillable"
    )


@pytest.mark.parametrize(
    "marker", ["recovered", "other_symbol", "target", "market_wide"]
)
def test_comparison_reconnects_only_invalidate_affected_windows(tmp_path, marker):
    open_at = at_kst(DAY, time(15, 40))
    decision = at_kst(DAY, time(16, 0, 1))
    expiry = at_kst(DAY, time(16, 5))
    resync = json.loads(
        resync_line(time(15, 45) if marker == "recovered" else time(16, 2))
    )
    if marker in ("other_symbol", "target"):
        resync["symbol"] = "005930" if marker == "other_symbol" else SYMBOL
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            json.dumps(resync),
            at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), expiry),
        ],
    )
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), decision, expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=open_at,
        closes_at=at_kst(DAY, time(20)),
        observed_at=expiry,
    )
    if marker in ("recovered", "other_symbol"):
        assert (passive.status, marketable.status) == ("not_fillable", "fillable")
    else:
        assert (passive.status, marketable.status) == (
            "undeterminable",
            "undeterminable",
        )


@pytest.mark.parametrize("malformed", [False, True])
def test_comparison_accepts_complete_legacy_frame_error_book(tmp_path, malformed):
    from tests.services.kr_session_replay.test_book_tape import (
        frame_error_line,
        live_fields,
    )

    start = at_kst(DAY, time(16))
    expiry = start + timedelta(minutes=5)
    fields = live_fields(asks=[103] * 10, bids=[99] * 10)
    fields[1] = "160000"
    opening = json.loads(
        frame_error_line(time(16), fields[:-1] if malformed else fields)
    )
    opening["reason"] = LEGACY_REASON
    write_tape(
        tmp_path,
        [
            json.dumps(opening),
            at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), expiry),
        ],
    )
    ask, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(seconds=1), expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=at_kst(DAY, time(15, 40)),
        closes_at=at_kst(DAY, time(20)),
        observed_at=expiry,
    )
    assert ask == (None if malformed else D(103))
    assert (passive.status, marketable.status) == (
        ("undeterminable", "undeterminable")
        if malformed
        else ("not_fillable", "fillable")
    )


@pytest.mark.parametrize(
    "problem", ["missing_kind", "malformed_kind", "bad_total", "nonlegacy_reason"]
)
def test_comparison_preserves_gaps_from_partial_recorder_evidence(tmp_path, problem):
    from tests.services.kr_session_replay.test_book_tape import (
        frame_error_line,
        live_fields,
    )

    start = at_kst(DAY, time(16))
    expiry = start + timedelta(minutes=5)
    if problem in ("missing_kind", "malformed_kind"):
        damaged = json.loads(resync_line(time(16, 2)))
        if problem == "missing_kind":
            del damaged["kind"]
        else:
            damaged["kind"] = "damaged"
    else:
        fields = live_fields(asks=[103] * 10, bids=[99] * 10)
        fields[1] = "160200"
        if problem == "bad_total":
            fields[43] = "invalid"
        damaged = json.loads(frame_error_line(time(16, 2), fields))
        if problem == "nonlegacy_reason":
            damaged["reason"] = "different recorder error"
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            json.dumps(damaged),
            at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), expiry),
        ],
    )
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(seconds=1), expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=start,
        closes_at=at_kst(DAY, time(20)),
        observed_at=expiry,
    )
    assert (passive.status, marketable.status) == ("undeterminable", "undeterminable")
    assert (
        aggregate([{"venue": "nxt_after", "arm": "passive", "status": passive.status}])[
            0
        ]["unfilled"]
        == 0
    )


@pytest.mark.parametrize("nxt_hint", ["none", "venue", "raw_tr", "envelope_tr"])
def test_comparison_ignores_krx_trade_errors_without_nxt_evidence(tmp_path, nxt_hint):
    start = at_kst(DAY, time(15, 51))
    expiry = at_kst(DAY, time(15, 55))
    error = {
        "kind": "frame_error",
        "market": "kr",
        "tr": "H0STCNT0",
        "received_at": at_kst(DAY, time(15, 52)).isoformat(),
        "raw": "0|H0STCNT0|001|malformed",
    }
    if nxt_hint == "venue":
        error["venue"] = "NXT"
    elif nxt_hint == "raw_tr":
        error["raw"] = "0|H0NXASP0|001|malformed"
    elif nxt_hint == "envelope_tr":
        error["tr"] = "H0NXASP0"
    write_tape(
        tmp_path,
        [
            book_line(time(15, 51), [(103, 1)], [(99, 1)]),
            json.dumps(error),
            at_receipt(book_line(time(15, 55), [(103, 1)], [(99, 1)]), expiry),
        ],
    )
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(seconds=1), expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=at_kst(DAY, time(15, 40)),
        closes_at=at_kst(DAY, time(20)),
        observed_at=expiry,
    )
    assert (passive.status, marketable.status) == (
        ("not_fillable", "fillable")
        if nxt_hint == "none"
        else ("undeterminable", "undeterminable")
    )


LEGACY_REASON = "book: malformed frame: NXT book has 62 fields per record, want 65"
OK = ("not_fillable", "fillable")
UNKNOWN = ("undeterminable", "undeterminable")


def frame_row(fields, *, clock=time(16, 2), count=1, legacy=False):
    row = json.loads(book_line(clock, [(103, 1)], [(99, 1)], symbol=fields[0]))
    row["received_at"] = at_kst(DAY, clock).isoformat()
    row["raw"] = f"0|H0NXASP0|{count:03}|" + "^".join(fields)
    if legacy:
        row.update(kind="frame_error", reason=LEGACY_REASON)
        del row["symbol"]
    return row


def frame_verdict(tmp_path, rows, *, expiry_row=True, observed_at=None):
    start = at_kst(DAY, time(16))
    expiry = start + timedelta(minutes=5)
    opening = book_line(time(16), [(103, 1)], [(99, 1)])
    terminal = at_receipt(book_line(time(16, 5), [(103, 1)], [(99, 1)]), expiry)
    write_tape(tmp_path, [opening, *rows, *([terminal] if expiry_row else [])])
    _, checks = replay(
        Entry(1, SYMBOL, D(100), D(105), start + timedelta(seconds=1), expiry),
        cli.comparison_tape(tmp_path, DAY, SYMBOL),
        opens_at=at_kst(DAY, time(15, 40)),
        closes_at=at_kst(DAY, time(20)),
        observed_at=observed_at or expiry,
    )
    return tuple(check.status for _, check in checks)


@pytest.mark.parametrize("legacy", [False, True], ids=["book", "legacy"])
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("cut_batch_stale_alias", UNKNOWN),
        ("cut_batch_current_alias", UNKNOWN),
        ("cut_single", OK),
        ("target_second", OK),
        ("target_crosses", ("fillable", "fillable")),
        ("other_numeric_asks", OK),
        ("other_ambiguous_asks", UNKNOWN),
        ("skew_60s", OK),
        ("skew_60s_plus_ns", UNKNOWN),
    ],
)
def test_raw_frame_record_boundaries(tmp_path, case, expected, legacy):
    from pandas import Timedelta, Timestamp

    first = record("005930", "160200", [(103, 1)], [(99, 1)])
    second = record(SYMBOL, "160200", [(103, 1)], [(99, 1)])
    if case.startswith("cut_batch"):
        first[62:65] = [
            "125900",
            "160200" if case.endswith("current_alias") else "100000",
            "0",
        ]
        second = record(SYMBOL, "160200", [(99, 1)], [(98, 1)])
        second[2] = "0"
        fields = (first + second)[:-6]
    elif case == "cut_single":
        fields = first[:62]
    else:
        if case.startswith("other"):
            ask = 160200 if case == "other_ambiguous_asks" else 183000
            second = record("000270", "160200", [(182900, 1), (ask, 1)], [(99, 1)])
        if case == "target_crosses":
            second = record(SYMBOL, "160200", [(99, 1)], [(98, 1)])
        fields = first[:62] + second[:62]
    row = frame_row(fields, count=1 if case == "cut_single" else 2, legacy=legacy)
    if case.startswith("skew"):
        received = Timestamp(at_kst(DAY, time(16, 3)))
        if case.endswith("plus_ns"):
            received += Timedelta(nanoseconds=1)
        row["received_at"] = received.isoformat()
    assert frame_verdict(tmp_path, [json.dumps(row)]) == expected


@pytest.mark.parametrize("legacy", [False, True], ids=["book", "legacy"])
@pytest.mark.parametrize(
    ("index", "value"),
    [
        (1, "160500 "),
        (1, " 160500"),
        (0, "000660 "),
        (1, "246000"),
        (1, "１６０５００"),
        (3, "103 "),
        (3, "-1"),
        (43, "x"),
        (44, str(2**63)),
    ],
)
def test_raw_frame_fields_are_verified_before_normalization(
    tmp_path, index, value, legacy
):
    fields = record(SYMBOL, "160500", [(103, 1)], [(99, 1)])[:62]
    fields[index] = value
    row = frame_row(fields, clock=time(16, 5), legacy=legacy)
    assert frame_verdict(tmp_path, [json.dumps(row)], expiry_row=False) == UNKNOWN


@pytest.mark.parametrize("issue", [None, "symbol", "reason"])
def test_only_recorded_legacy_envelope_can_seal_expiry(tmp_path, issue):
    fields = record(SYMBOL, "160500", [(103, 1)], [(99, 1)])[:62]
    row = frame_row(fields, clock=time(16, 5), legacy=True)
    if issue == "symbol":
        row["symbol"] = SYMBOL
    elif issue == "reason":
        row["reason"] = "H0NXASP0: 62 fields per record, want 65"
    assert frame_verdict(tmp_path, [json.dumps(row)], expiry_row=False) == (
        OK if issue is None else UNKNOWN
    )


def test_reconnect_and_book_at_expiry_share_a_receipt(tmp_path):
    marker = at_receipt(resync_line(time(16, 5)), at_kst(DAY, time(16, 5)))
    assert frame_verdict(tmp_path, [marker]) == UNKNOWN


@pytest.mark.parametrize("tail", ["clean", "rejected", "reconnect", "unobserved"])
def test_post_expiry_book_seals_only_across_a_clean_observed_interval(tmp_path, tail):
    seal = book_line(time(16, 5, 2), [(99, 1)], [(98, 1)])
    rows = []
    if tail == "rejected":
        row = json.loads(book_line(time(16, 5, 1), [(99, 1)], [(98, 1)]))
        row["raw"] = "0|H0NXASP0|001|truncated"
        rows.append(json.dumps(row))
    elif tail == "reconnect":
        rows.append(resync_line(time(16, 5, 1)))
    observed = at_kst(DAY, time(16, 5, 1 if tail == "unobserved" else 3))
    assert (
        frame_verdict(tmp_path, [*rows, seal], expiry_row=False, observed_at=observed)
        == {
            "clean": OK,
            "rejected": ("undeterminable", "fillable"),
            "reconnect": UNKNOWN,
            "unobserved": ("undeterminable", "fillable"),
        }[tail]
    )


@pytest.mark.parametrize(
    ("session_name", "decision_clock", "clip_clock", "close_clock"),
    [
        ("nxt_pre", time(8, 44), time(8, 45), time(8, 50)),
        ("nxt_after", time(19, 54), time(19, 55), time(20)),
    ],
)
def test_replay_clips_and_labels_arm_expiry(
    tmp_path, session_name, decision_clock, clip_clock, close_clock
):
    decision = at_kst(DAY, decision_clock)
    clipped = at_kst(DAY, clip_clock)
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "plan_id": 1,
                "symbol": SYMBOL,
                "price": "100",
                "upper": "105",
                "decided_at": decision.isoformat(),
                "expires_at": at_kst(DAY, close_clock).isoformat(),
            }
        )
    )
    after_expiry = kst(clipped + timedelta(seconds=1)).time()
    write_tape(
        tmp_path,
        [
            at_receipt(book_line(decision_clock, [(103, 1)], [(99, 1)]), decision),
            book_line(after_expiry, [(99, 1)], [(98, 1)]),
        ],
    )
    rows = cli.replay_file(plan, tmp_path, session_name)
    assert [(row["status"], row["expiry_clipped"]) for row in rows] == [
        ("not_fillable", True),
        ("fillable", True),
    ]
    assert {row["expires_at"] for row in rows} == {clipped.isoformat()}

"""hk 8200: run-gap detection, per-bar lag class, offer-aware zero-row reasons.

Synthetic days only (no database). Coverage: ``-k coverage``.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.services.research_candles import session_coverage as cov
from app.services.research_candles import session_coverage_sources as sources

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
KR_DATE = date(2026, 11, 24)
SCRIPT = REPO / "scripts" / "diagnose_session_coverage.py"
SOURCES = REPO / "app" / "services" / "research_candles" / "session_coverage_sources.py"


def _kst(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 11, 24, hour, minute, second, tzinfo=UTC) - timedelta(hours=9)


def _run_id(start: datetime, label: str | None = "kr") -> str:
    prefix = f"session-minutes-{label}-" if label else "session-minutes-"
    return f"{prefix}{start:%Y%m%dT%H%M%SZ}-0a1b2c3d"


def _timeline(*starts: datetime, market: str = "kr") -> cov.RunTimeline:
    return cov.build_run_timeline([_run_id(start, market) for start in starts], market)


def _bar(minute: datetime, run: datetime, *, symbol="005930", venue="KRX"):
    # both arguments are UTC instants (_kst already applies the offset)
    return cov.StoredMinute(
        symbol=symbol,
        venue=venue,
        session_segment="KRX_REGULAR",
        time_utc=minute,
        retrieved_at=run + timedelta(seconds=30),
        batch_id=_run_id(run),
    )


# ------------------------------------------------------------ run ids (8200) ---


def test_coverage_parse_run_start_reads_only_scheduled_runs_of_the_market() -> None:
    start = datetime(2026, 11, 24, 0, 5, tzinfo=UTC)
    assert cov.parse_run_start(_run_id(start, "kr"), "kr") == start
    assert cov.parse_run_start(_run_id(start, "us"), "us") == start
    # the futures collector writes no market label; its table is the market
    assert cov.parse_run_start(_run_id(start, None), "futures") == start
    # a label of another market, a labelled id for futures, a backfill id,
    # a fillwire id and a non-hex suffix are not runs of this collector
    assert cov.parse_run_start(_run_id(start, "us"), "kr") is None
    assert cov.parse_run_start(_run_id(start, "kr"), "futures") is None
    assert cov.parse_run_start(_run_id(start, None), "kr") is None
    assert cov.parse_run_start("session-minutes-backfill-kr-1", "kr") is None
    assert cov.parse_run_start("fillwire-20261124T000500Z-0a1b2c3d", "kr") is None
    assert cov.parse_run_start("session-minutes-kr-20261124T000500Z-zz", "kr") is None
    assert cov.parse_run_start(None, "kr") is None


def test_coverage_run_gap_names_the_missing_window_between_observed_runs() -> None:
    # runs at 09:05 and 09:20 KST: 09:10 and 09:15 are missing
    timeline = _timeline(_kst(9, 5), _kst(9, 20))
    assert len(timeline.gaps) == 1
    gap = timeline.gaps[0]
    assert gap.after_run == _kst(9, 5) and gap.before_run == _kst(9, 20)
    assert gap.missing_runs == (_kst(9, 10), _kst(9, 15))
    summary = cov._timeline_summary(timeline)
    assert summary["run_gaps"] == [
        {
            "after_run_kst": _kst(9, 5).astimezone(cov._KST).isoformat(),
            "before_run_kst": _kst(9, 20).astimezone(cov._KST).isoformat(),
            "missing_runs": 2,
            "missing_window_start_kst": _kst(9, 10).astimezone(cov._KST).isoformat(),
            "missing_window_end_kst": _kst(9, 15).astimezone(cov._KST).isoformat(),
        }
    ]


def test_coverage_run_jitter_is_not_a_gap_and_foreign_batches_never_open_one() -> None:
    # 6 minutes apart is within one cadence slot plus the 60 s tolerance
    assert _timeline(_kst(9, 5), _kst(9, 11)).gaps == ()
    assert _timeline(_kst(9, 5), _kst(9, 10, 30)).gaps == ()
    # a fillwire batch between two runs is not a run: no slot is added, no gap is made
    ids = [
        _run_id(_kst(9, 5)),
        "fillwire-20261124T001000Z-0a1b2c3d",
        _run_id(_kst(9, 10)),
    ]
    timeline = cov.build_run_timeline(ids, "kr")
    assert timeline.gaps == () and timeline.foreign_batches == 1
    assert [slot for slot, _ in timeline.slots] == [_kst(9, 5), _kst(9, 10)]


def test_coverage_run_timeline_without_runs_classifies_nothing() -> None:
    empty = cov.build_run_timeline([], "kr")
    assert empty.observed == () and empty.gaps == ()
    assert cov.classify_bar_lag(_kst(9, 7), _kst(9, 20), empty) == (
        "unclassified",
        "no_run_timeline",
    )


# ------------------------------------------------------------- lag class (8200) -


def test_coverage_bar_lag_after_missed_run_for_the_0906_bar() -> None:
    # 09:06 closes 09:07; the first possible run is 09:10, which is missing; 09:20 stored it
    timeline = _timeline(_kst(9, 5), _kst(9, 20))
    assert cov.classify_bar_lag(_kst(9, 7), _kst(9, 20), timeline) == (
        "after_missed_run",
        None,
    )


def test_coverage_bar_lag_on_time_and_late_in_run() -> None:
    timeline = _timeline(_kst(9, 5), _kst(9, 10), _kst(9, 15))
    # bar 09:00 (closes 09:01) is stored by its first run, 09:05
    assert cov.classify_bar_lag(_kst(9, 1), _kst(9, 5), timeline) == ("on_time", None)
    # bar 09:06 (closes 09:07) first could go to 09:10 (observed); it came in 09:15
    # with no run lost in between: late within normal runs
    assert cov.classify_bar_lag(_kst(9, 7), _kst(9, 15), timeline) == (
        "late_in_run",
        None,
    )


def test_coverage_bar_lag_closed_reasons_for_other_writers_and_no_slot() -> None:
    timeline = _timeline(_kst(9, 5), _kst(9, 20))
    assert cov.classify_bar_lag(_kst(9, 7), None, timeline) == (
        "unclassified",
        "other_writer_batch",
    )
    # no slot at or after the bar's close: the last observed run is before it
    assert cov.classify_bar_lag(_kst(9, 40), _kst(9, 20), timeline) == (
        "unclassified",
        "no_run_after_bar_close",
    )


def test_coverage_report_lists_the_0906_bar_and_the_missing_window() -> None:
    # 09:00-09:04 stored by run 09:05 (a bar closes after its minute); 09:05-09:19 by
    # run 09:20 (runs 09:10 and 09:15 lost). Every row carries its own batch id, as the collector writes it.
    rows = [
        _bar(_kst(9, minute), _kst(9, 5) if minute <= 4 else _kst(9, 20))
        for minute in range(0, 20)
    ]
    report = cov.coverage_report(
        rows,
        market="kr",
        session_date=KR_DATE,
        as_of=_kst(21, 0),
        run_timeline=cov.build_run_timeline(
            [_run_id(_kst(9, 5)), _run_id(_kst(9, 20))], "kr"
        ),
    )
    window = report["run_timeline"]["run_gaps"][0]
    assert window["missing_runs"] == 2
    assert window["missing_window_start_kst"].startswith("2026-11-24T09:10:00")
    assert window["missing_window_end_kst"].startswith("2026-11-24T09:15:00")
    bar_0906 = next(
        item
        for item in report["bar_lag"]
        if item["time_utc"] == (_kst(9, 6)).astimezone(UTC).isoformat()
    )
    assert bar_0906["lag_class"] == "after_missed_run"
    assert bar_0906["stored_run_kst"].startswith("2026-11-24T09:20:00")
    assert bar_0906["first_possible_run_kst"].startswith("2026-11-24T09:10:00")
    entry = next(e for e in report["entries"] if e["session_segment"] == "KRX_REGULAR")
    assert (
        entry["lag_classes"]["after_missed_run"] == 10
    )  # 09:05 .. 09:14, first slot lost
    assert entry["lag_classes"]["on_time"] == 10  # 09:00 .. 09:04 and 09:15 .. 09:19
    assert report["bar_lag_total"] == 10 and report["bar_lag_truncated"] is False


def test_coverage_report_without_run_timeline_keeps_the_old_keys() -> None:
    rows = [_bar(_kst(9, 0), _kst(9, 5))]
    report = cov.coverage_report(
        rows, market="kr", session_date=KR_DATE, as_of=_kst(21, 0)
    )
    assert "run_timeline" not in report and "bar_lag" not in report
    assert "lag_classes" not in report["entries"][0]


# -------------------------------------------------- zero-row reason (8200) ----


def test_coverage_symbol_with_no_offer_and_no_rows_is_not_selected() -> None:
    rows = [_bar(_kst(9, 0), _kst(9, 5))]
    report = cov.coverage_report(
        rows,
        market="kr",
        session_date=KR_DATE,
        as_of=_kst(21, 0),
        requested_symbols=["005930", "012330"],
        offered_symbols=frozenset(),
    )
    assert report["requested_zero_row"] == {"012330": "not_selected"}
    assert report["zero_row_basis"] == "db_only"


def test_coverage_offered_symbol_is_not_called_not_selected() -> None:
    report = cov.coverage_report(
        [],
        market="kr",
        session_date=KR_DATE,
        as_of=_kst(21, 0),
        requested_symbols=["267260"],
        offered_symbols=frozenset({"267260"}),
    )
    assert report["requested_zero_row"] == {"267260": "offered_unread"}


def test_coverage_fetch_error_still_wins_over_an_offer() -> None:
    evidence = [
        cov.run_evidence_from_report(
            {
                "targeted_symbols": ["000880"],
                "targets_cuts": [],
                "error_details": [
                    {"symbol": "000880", "venue": "KRX", "error_class": "Timeout"}
                ],
            }
        )
    ]
    report = cov.coverage_report(
        [],
        market="kr",
        session_date=KR_DATE,
        as_of=_kst(21, 0),
        requested_symbols=["000880", "000990"],
        run_evidence=evidence,
        offered_symbols=frozenset({"000880"}),
    )
    assert report["requested_zero_row"] == {
        "000880": "fetch_error",
        "000990": "not_selected",
    }
    assert report["zero_row_basis"] == "runs_and_db"


def test_coverage_closed_zero_row_reasons_are_unchanged() -> None:
    assert cov.ZERO_ROW_REASONS == (
        "not_selected",
        "cut_by_budget",
        "fetch_error",
        "no_trades_reported",
    )
    assert cov.OFFERED_ZERO_ROW_REASON == "offered_unread"


# ------------------------------------------------------ offer evidence (8200) ---


class _FakeConn:
    def __init__(self, movers, picks):
        self.movers, self.picks = movers, picks
        self.calls: list[dict] = []

    async def execute(self, statement, params):
        self.calls.append(dict(params))
        text_sql = str(statement)
        rows = self.movers if "invest_momentum" in text_sql else self.picks
        return [(symbol,) for symbol in rows]


def test_coverage_offer_evidence_unions_movers_and_admitted_picks() -> None:
    conn = _FakeConn(movers=["267260"], picks=["011170"])
    found = asyncio.run(
        sources.read_offered_symbols(
            conn,
            market="kr",
            session_date=KR_DATE,
            symbols=["267260", "011170", "012330"],
        )
    )
    assert found == frozenset({"267260", "011170"})
    assert conn.calls[0]["zone"] == "Asia/Seoul"


def test_coverage_offer_evidence_uses_the_et_day_for_us_and_none_for_futures() -> None:
    conn = _FakeConn(movers=["SPY"], picks=[])
    found = asyncio.run(
        sources.read_offered_symbols(
            conn, market="us", session_date=date(2026, 12, 15), symbols=["SPY"]
        )
    )
    assert found == frozenset({"SPY"})
    assert conn.calls[0]["zone"] == "America/New_York"
    no_db = _FakeConn(movers=["X"], picks=["X"])
    assert (
        asyncio.run(
            sources.read_offered_symbols(
                no_db, market="futures", session_date=KR_DATE, symbols=["MF200.2612"]
            )
        )
        == frozenset()
    )
    assert no_db.calls == []


def test_coverage_offer_module_is_select_only_on_the_two_sources() -> None:
    tree = ast.parse(SOURCES.read_text())
    statements = [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "text"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    assert len(statements) == 2
    for statement in statements:
        assert statement.lstrip().upper().startswith("SELECT ")
        for verb in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "CREATE", "ALTER"):
            assert f"{verb} " not in statement.upper()
    joined = " ".join(statements)
    assert "invest_momentum_event_snapshots" in joined
    assert "review.screener_pick_log" in joined
    assert "research." not in joined and "public." not in joined


def test_coverage_script_reads_batch_ids_for_the_whole_day() -> None:
    source = SCRIPT.read_text()
    tree = ast.parse(source)
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    run_queries = [s for s in literals if "DISTINCT batch_id" in s]
    assert len(run_queries) == 3
    assert all("symbol" not in s.split("WHERE", 1)[1] for s in run_queries)
    assert "b.batch_id" in " ".join(literals)
    assert "read_offered_symbols" in source

"""hk 7348 — pure difference report over synthetic rows (no DB, no network)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.services.kr_trading_flags import snapshot_diff as diff
from app.services.kr_trading_flags.store import FlagRecord

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
FRESH = NOW - timedelta(hours=1)
STALE = NOW - timedelta(hours=200)
HEADER = (
    "code,name,market,group,nxtSupported,tradingSuspended,krxTradingSuspended,"
    "nxtTradingSuspended,commonShare,spac,clearance,riskLevel,listDate,nxtOpenDate\n"
)


def _line(
    code: str,
    *,
    halted: bool = False,
    krx_halted: bool = False,
    clearance: bool = False,
    common: bool = True,
    spac: bool = False,
) -> str:
    return (
        f"{code},name,코스피,주권,False,{halted},{krx_halted},False,{common},{spac},"
        f"{clearance},1,2020-01-01,\n"
    )


def _write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def _rec(category: str, state: str, observed: datetime = FRESH) -> FlagRecord:
    return FlagRecord(
        category=category,
        state=state,
        raw_code=None,
        reason_code=None,
        effective_date=None,
        source="kis_master",
        observed_at=observed,
    )


# --- snapshot parsing -------------------------------------------------------


def test_parse_strips_toss_a_prefix_and_skips_invalid_codes(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "snap.csv",
        _line("005930", halted=True)
        + _line("A0007C0", clearance=True)  # Toss form of 0007C0
        + _line("A000390")  # Toss form of 000390
        + _line("12345")  # five characters: not a KR code
        + _line("0000390X")  # eight characters: not a KR code
        + _line("02564X"),  # six characters with a letter: valid
    )
    load = diff.parse_snapshot(path)
    assert load.invalid_code_rows == 2
    assert set(load.rows) == {"005930", "0007C0", "000390", "02564X"}
    assert load.rows["005930"].halted is True
    assert load.rows["0007C0"].clearance is True


@pytest.mark.parametrize(
    "raw", ["A000390", "A0007C0", "005930", "0256C0", "a0007c0", "0000390X"]
)
def test_toss_code_rule_matches_the_krx_list_importer(raw: str) -> None:
    from app.services.kr_symbol_universe_service import (
        normalize_krx_after_list_symbols,
    )

    expected = (
        normalize_krx_after_list_symbols([raw])[0]
        if diff.kr_symbol_from_toss_code(raw) is not None
        else None
    )
    if expected is None:
        with pytest.raises(ValueError):
            normalize_krx_after_list_symbols([raw])
    else:
        assert diff.kr_symbol_from_toss_code(raw) == expected


def test_parse_accepts_bom_and_rejects_bad_boolean(tmp_path: Path) -> None:
    path = tmp_path / "bom.csv"
    path.write_text("﻿" + HEADER + _line("005930", halted=True), encoding="utf-8")
    assert diff.parse_snapshot(path).rows["005930"].halted is True

    bad = _write(
        tmp_path,
        "bad.csv",
        "005930,n,코스피,주권,False,yes,False,False,True,False,False,1,,\n",
    )
    with pytest.raises(diff.SnapshotFormatError, match="tradingSuspended"):
        diff.parse_snapshot(bad)


def test_parse_rejects_duplicate_and_missing_columns(tmp_path: Path) -> None:
    dup = _write(tmp_path, "dup.csv", _line("005930") + _line("005930"))
    with pytest.raises(diff.SnapshotFormatError, match="duplicate"):
        diff.parse_snapshot(dup)

    no_spac = tmp_path / "nospac.csv"
    no_spac.write_text("code,tradingSuspended\n005930,False\n", encoding="utf-8")
    with pytest.raises(diff.SnapshotFormatError, match="missing columns"):
        diff.parse_snapshot(no_spac)


def test_halt_value_is_either_suspension_field(tmp_path: Path) -> None:
    path = _write(tmp_path, "h.csv", _line("000001", krx_halted=True) + _line("000002"))
    rows = diff.parse_snapshot(path).rows
    assert rows["000001"].halted is True
    assert rows["000002"].halted is False


# --- agreement classes ------------------------------------------------------


@pytest.mark.parametrize(
    ("record_state", "stale", "snapshot_flagged", "expected"),
    [
        ("halted", False, True, diff.AGREE_FLAGGED),
        ("none", False, False, diff.AGREE_CLEAR),
        ("halted", False, False, diff.DISAGREE_STORED_FLAGGED),
        ("none", False, True, diff.DISAGREE_STORED_CLEAR),
        ("unmapped", False, True, diff.STORED_UNMAPPED),
        (None, False, True, diff.UNKNOWN_NO_ROW),
        (None, True, True, diff.UNKNOWN_STALE),
    ],
)
def test_agreement_class_for_halt(
    record_state, stale, snapshot_flagged, expected
) -> None:
    record = None if record_state is None else _rec(diff.HALT_CATEGORY, record_state)
    cls = diff.agreement_class(
        diff.HALT_CATEGORY, record, stale=stale, snapshot_flagged=snapshot_flagged
    )
    assert cls == expected


def test_delisting_uses_in_progress_as_the_flagged_state() -> None:
    record = _rec(diff.DELISTING_CATEGORY, "in_progress")
    cls = diff.agreement_class(
        diff.DELISTING_CATEGORY, record, stale=False, snapshot_flagged=False
    )
    assert cls == diff.DISAGREE_STORED_FLAGGED


def test_unknown_state_outside_vocabulary_fails_loudly() -> None:
    record = _rec(diff.HALT_CATEGORY, "in_progress")
    with pytest.raises(ValueError):
        diff.agreement_class(
            diff.HALT_CATEGORY, record, stale=False, snapshot_flagged=True
        )


def test_no_row_is_never_read_as_none(tmp_path: Path) -> None:
    rows = diff.parse_snapshot(_write(tmp_path, "s.csv", _line("005930"))).rows
    result = diff.compare_snapshot(rows, {}, now=NOW)
    halt = result["categories"][diff.HALT_CATEGORY]["counts"]
    assert halt[diff.UNKNOWN_NO_ROW] == 1
    assert halt[diff.AGREE_CLEAR] == 0


def test_stale_stored_row_is_its_own_class(tmp_path: Path) -> None:
    rows = diff.parse_snapshot(
        _write(tmp_path, "s.csv", _line("005930", halted=True))
    ).rows
    records = {
        "005930": {diff.HALT_CATEGORY: _rec(diff.HALT_CATEGORY, "halted", STALE)}
    }
    result = diff.compare_snapshot(rows, records, now=NOW)
    halt = result["categories"][diff.HALT_CATEGORY]
    assert halt["counts"][diff.UNKNOWN_STALE] == 1
    assert halt["counts"][diff.DISAGREE_STORED_FLAGGED] == 0
    assert result["stale_stored_pairs"] == 1


def test_disagreements_are_listed_and_counted(tmp_path: Path) -> None:
    body = (
        _line("005930", halted=True)
        + _line("000660")
        + _line("A0007C0", clearance=True)
    )
    rows = diff.parse_snapshot(_write(tmp_path, "s.csv", body)).rows
    records = {
        "005930": {diff.HALT_CATEGORY: _rec(diff.HALT_CATEGORY, "none")},
        "000660": {diff.HALT_CATEGORY: _rec(diff.HALT_CATEGORY, "halted")},
        "0007C0": {diff.DELISTING_CATEGORY: _rec(diff.DELISTING_CATEGORY, "none")},
    }
    result = diff.compare_snapshot(rows, records, now=NOW)
    halt = result["categories"][diff.HALT_CATEGORY]
    assert halt["disagreements_total"] == 2
    assert {d["symbol"] for d in halt["disagreements"]} == {"005930", "000660"}
    delist = result["categories"][diff.DELISTING_CATEGORY]
    assert delist["disagreements_total"] == 1
    assert delist["disagreements"][0]["class"] == diff.DISAGREE_STORED_CLEAR


# --- list vs candidates -----------------------------------------------------


def _candidate(tmp_path: Path, body: str) -> dict:
    return diff.parse_snapshot(_write(tmp_path, "cand.csv", body)).rows


def test_primary_reason_precedence(tmp_path: Path) -> None:
    body = (
        _line("MGMT00", common=True)  # management (6503)
        + _line("ALRT00")  # alert (6503)
        + _line("HALT00")  # halt (6503)
        + _line("DLST00", clearance=False)  # delisting (6503)
        + _line("SPAC00", spac=True)  # spac, no 6503 reason
        + _line("NCOM00", common=False)  # not common, no 6503 reason
        + _line("NONE00")  # no reason
        + _line("MIX000", spac=True, common=False)  # spac and not common
    )
    candidates = _candidate(tmp_path, body)
    records = {
        "MGMT00": {"management": _rec("management", "designated")},
        "ALRT00": {"market_alert": _rec("market_alert", "warning")},
        "HALT00": {diff.HALT_CATEGORY: _rec(diff.HALT_CATEGORY, "halted")},
        "DLST00": {
            diff.DELISTING_CATEGORY: _rec(diff.DELISTING_CATEGORY, "in_progress")
        },
    }
    result = diff.compare_list([], candidates, records, now=NOW)
    by = {
        row["symbol"]: row["primary_reason"]
        for row in result["candidate_not_in_list"]["rows"]
    }
    assert by == {
        "MGMT00": diff.REASON_MANAGEMENT,
        "ALRT00": diff.REASON_ALERT,
        "HALT00": diff.REASON_HALT,
        "DLST00": diff.REASON_DELISTING,
        "SPAC00": diff.REASON_SPAC,
        "NCOM00": diff.REASON_NOT_COMMON,
        "NONE00": diff.REASON_UNEXPLAINED,
        "MIX000": diff.REASON_SPAC,
    }
    assert result["candidate_not_in_list"]["by_reason"][diff.REASON_UNEXPLAINED] == 1


def test_caution_is_a_label_not_a_reason(tmp_path: Path) -> None:
    candidates = _candidate(tmp_path, _line("CAUT00"))
    records = {"CAUT00": {"market_alert": _rec("market_alert", "caution")}}
    result = diff.compare_list([], candidates, records, now=NOW)
    assert (
        result["candidate_not_in_list"]["rows"][0]["primary_reason"]
        == diff.REASON_UNEXPLAINED
    )


def test_stale_record_does_not_exclude_and_is_counted(tmp_path: Path) -> None:
    candidates = _candidate(tmp_path, _line("HALT00"))
    records = {
        "HALT00": {diff.HALT_CATEGORY: _rec(diff.HALT_CATEGORY, "halted", STALE)}
    }
    result = diff.compare_list([], candidates, records, now=NOW)
    assert (
        result["candidate_not_in_list"]["rows"][0]["primary_reason"]
        == diff.REASON_UNEXPLAINED
    )
    assert result["stale_records_treated_as_unknown"] == 1


def test_in_list_not_candidate_and_overlap(tmp_path: Path) -> None:
    candidates = _candidate(tmp_path, _line("000100") + _line("000200"))
    result = diff.compare_list(["000100", "000300"], candidates, {}, now=NOW)
    assert result["candidate_and_listed"] == 1
    assert result["in_list_not_candidate"] == {"total": 1, "symbols": ["000300"]}
    assert result["candidate_not_in_list"]["total"] == 1


def test_summarize_list_empty_and_populated() -> None:
    symbols, meta = diff.summarize_list([])
    assert symbols == frozenset()
    assert meta["state"] == "not_imported"
    assert meta["list_asof_min"] is None

    symbols, meta = diff.summarize_list(
        [("000100", "krx", NOW), ("000200", "krx", NOW - timedelta(days=1))]
    )
    assert symbols == frozenset({"000100", "000200"})
    assert meta["state"] == "imported"
    assert meta["rows"] == 2
    assert meta["list_sources"] == ["krx"]


# --- report assembly --------------------------------------------------------


def test_build_report_truncates_lists_but_keeps_totals(tmp_path: Path) -> None:
    body = "".join(_line(f"0001{i:02d}", halted=True) for i in range(5))
    snapshot = diff.parse_snapshot(_write(tmp_path, "s.csv", body))
    candidates = diff.parse_snapshot(
        _write(tmp_path, "c.csv", _line("000999", spac=True))
    )
    report = diff.build_report(
        snapshot=snapshot,
        candidates=candidates,
        records={},
        list_rows=[("000001", "krx", NOW)],
        now=NOW,
        first_n=2,
        snapshot_name="s.csv",
        candidates_name="c.csv",
    )
    halt = report["stored_flag_agreement"]["categories"][diff.HALT_CATEGORY]
    assert halt["disagreements_total"] == 0  # no stored rows: unknown, not disagreement
    assert halt["counts"][diff.UNKNOWN_NO_ROW] == 5
    assert report["snapshot"]["rows"] == 5
    assert report["krx_after_list"]["state"] == "imported"
    assert report["list_vs_candidates"]["candidate_not_in_list"]["total"] == 1
    assert (
        report["list_vs_candidates"]["candidate_not_in_list"]["rows"][0][
            "primary_reason"
        ]
        == diff.REASON_SPAC
    )
    assert len(report["list_vs_candidates"]["in_list_not_candidate"]["symbols"]) == 1

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

from research.kr_corpus.backtest.holdout_guard import (
    HoldoutDateBlocked,
    HoldoutPathBlocked,
    HoldoutPolicy,
)
from research.kr_swing import run as run_module
from research.kr_swing.data import (
    DiagnosticNotConfirmed,
    ExportMismatch,
    load_panel,
)
from research.kr_swing.replay import evaluate_split
from research.kr_swing.report import (
    CORPUS_DISCLOSURE,
    REPO_ROOT,
    exploration_report,
)
from research.kr_swing.run import PrivateDirInsideRepo, check_private_dir
from tests.research.kr_swing.helpers import calendar, listing_rows, write_export

pytestmark = pytest.mark.unit

import research.kr_swing.data as data_module  # noqa: E402

DAYS = calendar(700, date(2021, 1, 1))  # runs into 2023


def _export(tmp_path):
    close = [100.0] * len(DAYS)
    close[300] = 130.0  # breakout inside the exploration split
    close[640] = 130.0  # a breakout dated 2023: only the diagnostic split may see it
    listings = [
        listing_rows("SECRET1", DAYS, close=close, volume=100_000_000.0),
        listing_rows("SECRET2", DAYS, close=100.0, volume=100_000_000.0),
    ]
    root = tmp_path / "export"
    return root, write_export(root, listings)


@pytest.mark.parametrize(
    "last", [date(2025, 1, 1), date(2025, 6, 30), date(2026, 7, 31)]
)
def test_the_holdout_is_refused_before_any_file_is_opened(tmp_path, last):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(HoldoutDateBlocked):
        load_panel(missing, last_session=last, allow_diagnostic=True)


def test_the_diagnostic_years_need_the_explicit_flag(tmp_path):
    with pytest.raises(DiagnosticNotConfirmed):
        load_panel(tmp_path / "x", last_session=date(2023, 1, 3))


def test_the_exploration_read_never_contains_a_later_session(tmp_path):
    root, pins = _export(tmp_path)
    panel, _ = load_panel(root, last_session=date(2022, 12, 31), pins=pins)
    assert max(panel.calendar) <= date(2022, 12, 31)
    full, _ = load_panel(
        root, last_session=date(2024, 12, 31), allow_diagnostic=True, pins=pins
    )
    assert max(full.calendar) > date(2022, 12, 31)


def test_a_changed_export_is_refused_by_the_registered_pins(tmp_path):
    root, pins = _export(tmp_path)
    bad = dict(pins, dataset_parquet_sha256_kr="0" * 64)
    with pytest.raises(ExportMismatch):
        load_panel(root, last_session=date(2022, 12, 31), pins=bad)


def test_a_future_breakout_does_not_leak_into_the_exploration_result(tmp_path):
    root, pins = _export(tmp_path)
    panel, _ = load_panel(root, last_session=date(2022, 12, 31), pins=pins)
    result = evaluate_split(panel, "exploration", date(2015, 1, 1), date(2022, 12, 31))
    assert result.last_session <= date(2022, 12, 31)
    assert (result.rows["session"] <= date(2022, 12, 31)).all()


def test_the_private_directory_inside_the_repository_is_refused():
    with pytest.raises(PrivateDirInsideRepo):
        check_private_dir(REPO_ROOT / "research" / "private-out")
    with pytest.raises(PrivateDirInsideRepo):
        check_private_dir(REPO_ROOT)
    outside = check_private_dir(Path("/tmp") / "kr-swing-private")
    assert REPO_ROOT.resolve() not in outside.parents


def test_report_run_writes_aggregates_only_and_the_diagnostic_needs_the_flag(
    tmp_path, monkeypatch
):
    root, pins = _export(tmp_path)
    monkeypatch.setattr(run_module, "read_manifest_pins", lambda _p: pins)
    out, private = tmp_path / "reports", tmp_path / "private"

    assert (
        run_module.main(
            [
                "report",
                "--export-dir",
                str(root),
                "--private-dir",
                str(private),
                "--out-dir",
                str(out),
            ]
        )
        == 0
    )
    assert [p.name for p in out.iterdir()] == [run_module.EXPLORATION_REPORT]
    text = (out / run_module.EXPLORATION_REPORT).read_text()
    assert "SECRET" not in text
    assert re.search(r"^Experiment-Manifest-Sha256: [0-9a-f]{64}$", text, re.M)
    assert re.search(r"^Experiment-Test-Look: no$", text, re.M)
    csv = (private / "kr_swing_signals_exploration.csv").read_text()
    assert "SECRET" in csv  # the symbol-level rows live only in the private dir

    assert (
        run_module.main(
            [
                "report",
                "--export-dir",
                str(root),
                "--private-dir",
                str(tmp_path / "p2"),
                "--out-dir",
                str(tmp_path / "r2"),
                "--confirm-diagnostic-look",
            ]
        )
        == 0
    )
    diag = (tmp_path / "r2" / run_module.DIAGNOSTIC_REPORT).read_text()
    assert re.search(r"^Experiment-Test-Look: yes$", diag, re.M)
    assert "SECRET" not in diag


def test_the_report_keeps_the_two_sections_apart_and_carries_the_disclosure(tmp_path):
    root, pins = _export(tmp_path)
    panel, ident = load_panel(root, last_session=date(2022, 12, 31), pins=pins)
    result = evaluate_split(panel, "exploration", date(2015, 1, 1), date(2022, 12, 31))
    text = exploration_report(
        result,
        {
            "parquet_sha256": ident.parquet_sha256,
            "manifest_sha256": ident.manifest_sha256,
        },
        "0" * 64,
        "test",
    )
    assert text.index("Section 1") < text.index("Section 2")
    first, second = text.split("## Section 2")
    assert "target first" not in first and "target first" in second
    assert "D+20" in first and "D+20" not in second
    assert "in-window" in text and "unresolved same-bar" in text
    for group in ("A", "B", "B_floor", "C"):
        assert f"| {group} |" in text


def test_the_disclosure_is_verbatim_from_the_corpus_readme():
    readme = (REPO_ROOT / "research/kr_corpus/README.md").read_text()
    start = readme.index("OHLC 트리거 로직")
    end = readme.index(
        "it must still treat the result as conditional on this limitation."
    )
    expected = readme[
        start : end
        + len("it must still treat the result as conditional on this limitation.")
    ]
    assert CORPUS_DISCLOSURE.replace("\n\n", "\n\n") == expected


def test_an_export_file_resolving_into_the_holdout_is_refused_before_it_is_opened(
    tmp_path, monkeypatch
):
    root, pins = _export(tmp_path)
    holdout = tmp_path / "holdout"
    holdout.mkdir()
    (holdout / "elsewhere.parquet").write_bytes(
        (root / "kr_daily_causal.v1.parquet").read_bytes()
    )
    (root / "kr_daily_causal.v1.parquet").unlink()
    (root / "kr_daily_causal.v1.parquet").symlink_to(holdout / "elsewhere.parquet")
    policy = HoldoutPolicy(holdout, date(2025, 1, 1), date(2026, 7, 31))
    real = data_module.assert_path_not_holdout
    monkeypatch.setattr(
        data_module, "assert_path_not_holdout", lambda p: real(p, policy=policy)
    )
    opened: list[object] = []
    monkeypatch.setattr(data_module, "verify_export", lambda d: opened.append(d))
    with pytest.raises(HoldoutPathBlocked):
        load_panel(root, last_session=date(2022, 12, 31), pins=pins)
    assert opened == []  # the hash/read step was never reached


def test_a_split_without_signals_gives_empty_tables_not_a_key_error(
    tmp_path, monkeypatch
):
    flat = [listing_rows("FLAT", DAYS, close=100.0, volume=1_000.0)]
    root = tmp_path / "flat"
    pins = write_export(root, flat)
    monkeypatch.setattr(run_module, "read_manifest_pins", lambda _p: pins)
    out = tmp_path / "out"
    assert (
        run_module.main(
            [
                "report",
                "--export-dir",
                str(root),
                "--private-dir",
                str(tmp_path / "p"),
                "--out-dir",
                str(out),
            ]
        )
        == 0
    )
    csv = (tmp_path / "p" / "kr_swing_signals_exploration.csv").read_text().splitlines()
    assert len(csv) == 1 and csv[0].startswith("split,group")
    assert "| A | 0 | 0 |" in (out / run_module.EXPLORATION_REPORT).read_text()


def test_a_colliding_destination_fails_before_anything_is_written(
    tmp_path, monkeypatch
):
    root, pins = _export(tmp_path)
    monkeypatch.setattr(run_module, "read_manifest_pins", lambda _p: pins)
    out = tmp_path / "out"
    out.mkdir()
    (out / run_module.DIAGNOSTIC_REPORT).write_text("taken")
    private = tmp_path / "private"
    with pytest.raises(FileExistsError):
        run_module.main(
            [
                "report",
                "--export-dir",
                str(root),
                "--private-dir",
                str(private),
                "--out-dir",
                str(out),
                "--confirm-diagnostic-look",
            ]
        )
    assert not private.exists()
    assert [p.name for p in out.iterdir()] == [run_module.DIAGNOSTIC_REPORT]

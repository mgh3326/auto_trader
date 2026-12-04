from __future__ import annotations

from datetime import date

import pytest

from research.data_plane import cli
from research.data_plane.calendars import bar_available_at
from research.data_plane.contract import DATASET_ACTIONS, DATASET_BARS, iso, make_row
from research.data_plane.registry import register_root
from research.data_plane.store import dataset_lock, partition_path, publish_partition


def _publish(root):
    day = date(2026, 10, 30)
    available = bar_available_at("kr", day)
    row = make_row(
        instrument="005930",
        venue="KOSPI",
        event_time=iso(available),
        available_at=iso(available),
        observed_at=iso(available),
        source="fixture",
        source_version="v1",
        bar_date=day.isoformat(),
        open="1",
        high="1",
        low="1",
        close="1",
        volume=1,
    )
    with dataset_lock(root, DATASET_BARS, "kr"):
        publish_partition(
            root,
            dataset=DATASET_BARS,
            market="kr",
            day=day,
            rows=[row],
            meta={"coverage": 1.0, "served_by": "fixture"},
        )
    return day


@pytest.mark.unit
def test_register_dry_run_and_commit_are_idempotent(tmp_path):
    _publish(tmp_path)
    stored = {}

    def insert(rows):
        inserted = 0
        for row in rows:
            key = tuple(
                row[name]
                for name in (
                    "market",
                    "dataset",
                    "partition_date",
                    "version",
                    "manifest_sha256",
                )
            )
            if key not in stored:
                stored[key] = row
                inserted += 1
        return inserted

    preview = register_root(tmp_path)
    assert len(preview.valid) == 1
    assert preview.inserted == 0
    assert stored == {}

    first = register_root(tmp_path, commit=True, insert=insert)
    second = register_root(tmp_path, commit=True, insert=insert)
    assert first.inserted == 1
    assert second.inserted == 0
    row = next(iter(stored.values()))
    assert row["coverage_ratio"] == 1.0
    assert row["served_by"] == "fixture"
    assert row["file_path"].endswith("bars_1d/kr/date=2026-10-30/rows.jsonl.gz")


@pytest.mark.unit
def test_register_cli_defaults_to_database_free_dry_run(tmp_path, monkeypatch, capsys):
    _publish(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    code = cli.main(["register", "--root", str(tmp_path)])

    out = capsys.readouterr()
    assert code == 0
    assert "미리보기: 유효 1개, 신규 등록 0개, 거부 0개" in out.out
    assert out.err == ""


@pytest.mark.unit
def test_register_reports_corrupt_sha_without_inserting(tmp_path):
    day = _publish(tmp_path)
    partition_path(tmp_path, DATASET_BARS, "kr", day).write_bytes(b"corrupt")
    inserted = []

    report = register_root(
        tmp_path, commit=True, insert=lambda rows: inserted.extend(rows) or len(rows)
    )

    assert report.valid == []
    assert report.inserted == 0
    assert inserted == []
    assert len(report.failures) == 1
    assert "sha256 differs from manifest" in report.failures[0].reason


@pytest.mark.unit
def test_register_cli_reports_corrupt_partition(tmp_path, capsys):
    day = _publish(tmp_path)
    partition_path(tmp_path, DATASET_BARS, "kr", day).write_bytes(b"corrupt")

    code = cli.main(["register", "--root", str(tmp_path)])

    out = capsys.readouterr()
    assert code == 1
    assert "거부 1개" in out.out
    assert "sha256 differs from manifest" in out.err


@pytest.mark.unit
def test_register_accepts_empty_partition_from_publisher(tmp_path):
    day = date(2026, 10, 30)
    with dataset_lock(tmp_path, DATASET_ACTIONS, "kr"):
        publish_partition(
            tmp_path,
            dataset=DATASET_ACTIONS,
            market="kr",
            day=day,
            rows=[],
            meta={"coverage": 1.0, "missing": []},
        )

    report = register_root(tmp_path)

    assert report.failures == []
    assert len(report.valid) == 1
    assert report.valid[0].row_count == 0
    assert report.valid[0].available_at is None


@pytest.mark.unit
def test_register_rejects_missing_or_non_directory_root(tmp_path):
    missing = tmp_path / "missing"
    file_root = tmp_path / "not-a-directory"
    file_root.write_text("file")

    with pytest.raises(FileNotFoundError):
        register_root(missing)
    with pytest.raises(NotADirectoryError):
        register_root(file_root)

    assert cli.main(["register", "--root", str(missing)]) == 2


@pytest.mark.unit
def test_register_ignores_valid_json_manifest_tail_without_newline(tmp_path):
    _publish(tmp_path)
    manifest = tmp_path / DATASET_BARS / "kr" / "manifest.jsonl"
    manifest.write_bytes(manifest.read_bytes().rstrip(b"\n"))

    report = register_root(tmp_path)

    assert report.valid == []
    assert report.failures == []

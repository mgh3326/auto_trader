"""Sealed-partition guard for the corpus extractor (hk 7262)."""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest

from research.orb_rvol.extract import (
    EXPECTED_YEARS,
    guard_parquet_file,
    guard_year_dir,
)


def test_accepts_dataset_years() -> None:
    for year in EXPECTED_YEARS:
        assert (
            guard_year_dir(Path(f"/corpus/dataset/freq=1m/market=us/year={year}"))
            == year
        )


def test_refuses_holdout_tree() -> None:
    with pytest.raises(SystemExit):
        guard_year_dir(Path("/corpus/holdout/freq=1m/market=us/year=2025"))


def test_refuses_year_2025_and_later() -> None:
    for year in (2025, 2026, 2030):
        with pytest.raises(SystemExit):
            guard_year_dir(Path(f"/corpus/dataset/freq=1m/market=us/year={year}"))


def test_refuses_non_year_partition() -> None:
    with pytest.raises(SystemExit):
        guard_year_dir(Path("/corpus/dataset/freq=1m/market=us"))


def _write_part(root: Path, rel: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"symbol": ["X"], "v": [1]}).to_parquet(path, index=False)
    return path


def test_guard_parquet_file_accepts_normal_file(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    f = _write_part(root, "year=2024/part-00000.parquet")
    assert guard_parquet_file(f, root) == f.resolve()


def test_guard_parquet_file_refuses_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    outside = _write_part(tmp_path, "elsewhere/part-00000.parquet")
    link = root / "year=2024" / "part-00001.parquet"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    with pytest.raises(SystemExit):
        guard_parquet_file(link, root)


def test_guard_parquet_file_refuses_holdout_target(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    sealed = _write_part(tmp_path, "holdout/year=2025/part-00000.parquet")
    link = root / "year=2024" / "part-00002.parquet"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(sealed)
    with pytest.raises(SystemExit):
        guard_parquet_file(link, root)


def test_guard_parquet_file_refuses_hardlink(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    f = _write_part(root, "year=2024/part-00003.parquet")
    alias = root / "year=2024" / "part-00004.parquet"
    os.link(f, alias)
    with pytest.raises(SystemExit):
        guard_parquet_file(alias, root)


def test_guard_parquet_file_refuses_sealed_year_dir(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    f = _write_part(root, "year=2025/part-00000.parquet")
    with pytest.raises(SystemExit):
        guard_parquet_file(f, root)


def test_write_tagged_parquet_carries_corpus_metadata(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    from research.orb_rvol.extract import write_tagged_parquet

    df = pd.DataFrame({"symbol": ["X"], "v": [1]})
    out = tmp_path / "out.parquet"
    write_tagged_parquet(
        df,
        out,
        {b"SURVIVORSHIP_BIASED": b"TRUE", b"corpus_id": b"us-intraday-corpus-v1"},
    )
    meta = pq.read_schema(out).metadata or {}
    assert meta[b"SURVIVORSHIP_BIASED"] == b"TRUE"
    assert meta[b"corpus_id"] == b"us-intraday-corpus-v1"
    assert meta[b"hk_task"] == b"7262"
    # Round-trips as a normal frame.
    assert pd.read_parquet(out).equals(df)

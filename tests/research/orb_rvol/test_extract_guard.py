"""Sealed-partition guard for the corpus extractor (hk 7262)."""

from __future__ import annotations

from pathlib import Path

import pytest

from research.orb_rvol.extract import EXPECTED_YEARS, guard_year_dir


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

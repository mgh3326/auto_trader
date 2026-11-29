from __future__ import annotations

from datetime import date

import pytest

from research.kr_sector_rs.cli import check_registration, main
from research.kr_sector_rs.data import ReadOnlyViolation, _in_window_only, assert_select
from research.kr_sector_rs.spec import DESIGN_END, DESIGN_START


def test_preregistration_matches_registry_and_keeps_k_zero():
    assert len(check_registration()) == 64


def test_dry_run_prints_plan_without_opening_database(capsys):
    assert main(["--window", "design", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert '"window_kind": "design_only_no_verdict"' in output
    assert '"sealed_2025_plus_read": false' in output
    assert "READ ONLY" in output


def test_reader_rejects_any_window_other_than_registered_2024_design():
    _in_window_only(DESIGN_START, DESIGN_END)
    with pytest.raises(ValueError, match="2024 design window"):
        _in_window_only(date(2025, 1, 2), date(2025, 12, 31))


def test_database_boundary_accepts_only_one_select():
    assert_select("SELECT symbol FROM public.kr_symbol_universe")
    for sql in (
        "UPDATE public.kr_symbol_universe SET is_active = false",
        "SELECT symbol FROM public.kr_symbol_universe; DELETE FROM public.kr_symbol_universe",
        "SELECT nextval('some_sequence')",
    ):
        with pytest.raises(ReadOnlyViolation):
            assert_select(sql)

"""The v1 definitions are data with a content hash (hk 8600)."""

from __future__ import annotations

import pytest

from app.services.kr_signals.definitions import (
    DEFINITIONS_V1,
    MIN_SESSION_COVERAGE,
    SIGNALS,
    STAGES,
    definition_versions,
)

pytestmark = pytest.mark.unit

#: Pinned content hashes. A change to any v1 parameter must be a new version, so
#: this test fails until a v2 is added instead of editing v1 in place.
PINNED_V1_HASHES = {
    "high52": "c879a3b0e56d731d7737e6cd6021101768a4fa8aba91043480149e0a2e7899b1",
    "vol": "644b3185f277a7bbb7f4dc0159d3e956a5e24c8b6d35fd5b4c564f5f1d47d890",
    "rs": "36a3ef3533097a76ee639935978dd5fb18d15ecf5484b3d1d7124d00891a8ba7",
}


def test_v1_parameter_hashes_are_pinned() -> None:
    assert {n: d.params_sha256 for n, d in DEFINITIONS_V1.items()} == PINNED_V1_HASHES


def test_every_signal_has_a_v1_definition_marked_as_quantus_public_criteria() -> None:
    assert set(DEFINITIONS_V1) == set(SIGNALS)
    assert definition_versions() == dict.fromkeys(SIGNALS, "v1")
    for definition in DEFINITIONS_V1.values():
        assert definition.basis == "specified"
        assert definition.inference["source"]
        assert definition.inference["label"] == "퀀터스 공개 정의 기반"


def test_the_published_values_are_fixed() -> None:
    assert DEFINITIONS_V1["high52"].params == {
        "window_sessions": 252,
        "near_pct": "0.05",
        "breakout_pct": "0.03",
        "breakout_recent_sessions": 3,
        "minimum_sessions": 200,
    }
    assert DEFINITIONS_V1["vol"].params == {
        "baseline_sessions": 20,
        "surge_ratio": "1.8",
        "near_high_sessions": 20,
        "near_high_fraction": "0.98",
        "require_new_high": True,
    }
    assert DEFINITIONS_V1["rs"].params == {
        "horizon_months": [3, 6, 9, 12],
        "weights": ["2", "1", "1", "1"],
        "leader_percentile": 90,
    }
    assert str(MIN_SESSION_COVERAGE) == "0.95"


def test_stage_sets_match_the_database_check_constraint() -> None:
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[3]
        / "alembic"
        / "versions"
        / "20261209_hk8600_kr_signals.py"
    ).read_text(encoding="utf-8")
    for signal, stages in STAGES.items():
        for stage in stages:
            assert f"'{stage}'" in migration, (signal, stage)
    assert "signal = 'rs' AND stage = 'leader'" in migration

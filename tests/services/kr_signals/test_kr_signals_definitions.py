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
    "high52": "a93265e214032c22ed805c6ee51df46f2830f9d62e0e91163de5b5f997beb3aa",
    "vol": "62e97f8b60aa46df0a0f0609b42470a96dc735e511d9c87ea1ea0f9d49a640d8",
    "rs": "abd517a3db933ea3bbc7d4f775a573d68204617aaec737d2de566531ca7a74ec",
}


def test_v1_parameter_hashes_are_pinned() -> None:
    assert {n: d.params_sha256 for n, d in DEFINITIONS_V1.items()} == PINNED_V1_HASHES


def test_every_signal_has_a_v1_definition_marked_inferred() -> None:
    assert set(DEFINITIONS_V1) == set(SIGNALS)
    assert definition_versions() == dict.fromkeys(SIGNALS, "v1")
    for definition in DEFINITIONS_V1.values():
        assert definition.basis == "inferred"
        assert definition.inference["source"]
        assert definition.inference["inferred"]


def test_the_inferred_values_are_the_ones_fixed_before_the_comparison() -> None:
    assert DEFINITIONS_V1["high52"].params == {
        "window_sessions": 252,
        "near_pct": "0.05",
        "breakout_pct": "0.03",
        "breakout_max_days": 3,
    }
    assert DEFINITIONS_V1["vol"].params == {
        "baseline_sessions": 20,
        "surge_ratio": "1.8",
        "near_high_sessions": 20,
        "near_high_fraction": "0.98",
    }
    assert DEFINITIONS_V1["rs"].params == {
        "horizons": [63, 126, 189, 252],
        "weights": ["0.4", "0.2", "0.2", "0.2"],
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

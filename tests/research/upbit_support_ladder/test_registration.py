"""The manifest, the pre-registration text, the code and the Pine mirror agree."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.run import (
    FROZEN_FILES,
    frozen_code_hashes,
    verify_registration,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "research" / "upbit_support_ladder"
MANIFEST = ROOT / "research/experiments/manifests/hk-8590-upbit-support-ladder.json"
REGISTRY = ROOT / "research/experiments/registry.json"
PINE = ROOT / "research/tradingview/pine/upbit_support_ladder.pine"
HYPOTHESIS = "HK-8590-upbit-support-ladder"


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_manifest_pins_the_frozen_code_and_the_prereg_text():
    hashes = _manifest()["hashes"]
    actual = frozen_code_hashes()
    for name in FROZEN_FILES:
        assert hashes[f"code_{name.removesuffix('.py')}_sha256"] == actual[name], name
    assert hashes["preregistration_sha256"] == _sha(PACKAGE / "PREREG.md")


def test_the_manifest_carries_exactly_the_config_constants():
    hashes = _manifest()["hashes"]
    assert hashes["rule_constants"] == C.constants_line()
    assert (
        hashes["rule_constants_sha256"]
        == hashlib.sha256(C.constants_line().encode()).hexdigest()
    )


def test_draft_leaves_future_data_pending_and_preserves_historical_coverage():
    hashes = _manifest()["hashes"]
    data = PACKAGE / "data_manifest.json"
    assert "pending" in hashes["dataset_manifest_file_sha256"]
    parsed = json.loads(data.read_text())
    assert parsed["window"]["end_exclusive_utc"] == C.DATA_END
    assert sorted(parsed["markets"]) == sorted(C.MARKETS)
    assert not parsed["failures"]


def test_the_registry_keeps_the_historical_look_and_blocks_the_draft(tmp_path):
    registry = json.loads(REGISTRY.read_text())
    entry = next(h for h in registry["hypotheses"] if h["id"] == HYPOTHESIS)
    manifest = json.loads(MANIFEST.read_bytes())
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert entry["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert manifest["status"] == "draft"
    assert entry["status"] == "retired"
    assert manifest["cumulative_k"]["prior_k"] == entry["k"] == 1
    (look,) = entry["test_looks"]
    assert look["manifest_sha256"] in entry["previous_manifest_sha256"]
    assert look["report_sha256"] == _sha(ROOT / look["report"])
    with pytest.raises(RuntimeError, match="not the sealed manifest"):
        verify_registration(tmp_path, MANIFEST, REGISTRY)
    assert manifest["hypothesis_id"] == HYPOTHESIS


def test_the_pine_header_constants_are_the_config_constants():
    text = PINE.read_text(encoding="utf-8")
    line = next(x for x in text.splitlines() if x.startswith("// AT-CONSTANTS:"))
    assert line == f"// AT-CONSTANTS: {C.constants_line()}"


def test_the_pine_inputs_default_to_the_config_values():
    text = PINE.read_text(encoding="utf-8")
    inputs = {
        m.group("name"): m.group("value")
        for m in re.finditer(
            r'= input\.(?:int|float)\((?P<value>[-0-9.e]+), "(?P<name>[A-Z0-9_]+)"',
            text,
        )
    }
    expected = dict(C.constants_pairs())
    for name, value in inputs.items():
        assert name in expected, name
        assert float(value) == pytest.approx(float(expected[name])), name
    for name in (
        "ATR_PERIOD",
        "ATR_BASE_LOOKBACK",
        "DROP_LOOKBACK",
        "D_TRIGGER",
        "D_REARM",
        "RANGE_WINDOW",
        "RANGE_MAX",
        "LOCKOUT",
        "SWING_K",
        "SUPPORT_LOOKBACK",
        "TOL",
        "SEP",
        "N_MAX",
        "REC_BOUNCE",
        "PB_DEPTH",
        "FEE",
        "SLIP_TAKER",
    ):
        assert name in inputs, f"Pine has no input for {name}"


def test_draft_range_low_uses_the_configured_lookback_and_decision_slot():
    feature = next(
        f for f in _manifest()["features"] if f["name"].startswith("지지 후보")
    )
    assert f"직전 {C.SUPPORT_LOOKBACK}슬롯 및 결정 슬롯" in feature["name"]

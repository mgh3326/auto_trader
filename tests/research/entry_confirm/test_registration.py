"""The manifest, the pre-registration text, the code and the data pin agree (hk 8853)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from research.entry_confirm import config as C
from research.entry_confirm.run import (
    DATA_MANIFEST,
    FROZEN_FILES,
    HYPOTHESIS_ID,
    canonical_manifest_sha,
    dependency_hashes,
    frozen_code_hashes,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "research" / "entry_confirm"
MANIFEST = ROOT / "research/experiments/manifests/hk-8853-entry-confirm.json"
REGISTRY = ROOT / "research/experiments/registry.json"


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


def test_the_manifest_pins_the_hk_8846_files_this_package_imports():
    hashes = _manifest()["hashes"]
    for key, value in dependency_hashes().items():
        assert hashes[f"dep_{key}_sha256"] == value, key
    assert hashes["dataset_manifest_file_sha256"] == _sha(DATA_MANIFEST)


def test_the_manifest_carries_exactly_the_config_constants():
    hashes = _manifest()["hashes"]
    assert hashes["rule_constants"] == C.constants_line()
    assert (
        hashes["rule_constants_sha256"]
        == hashlib.sha256(C.constants_line().encode()).hexdigest()
    )


def test_the_registry_holds_this_manifest_and_no_look_before_the_report_exists():
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    entry = next(h for h in registry["hypotheses"] if h["id"] == HYPOTHESIS_ID)
    assert entry["manifest_sha256"] == canonical_manifest_sha(MANIFEST)
    assert entry["k"] == len(entry["test_looks"]) <= 1


def test_the_inherited_constants_are_the_hk_8846_ones():
    from research.fib_reaction import config as FC

    assert C.FIB == FC.FIB and C.CONTROL == FC.CONTROL
    assert C.LEVEL_WINDOW_BARS == FC.LEVEL_WINDOW_BARS == 24
    assert C.EXPIRY_BARS == 36
    assert (C.TEST_START, C.TEST_END) == (FC.TEST_START, FC.TEST_END)

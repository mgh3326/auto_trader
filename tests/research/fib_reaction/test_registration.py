"""The manifest, the pre-registration text, the code and the data pin agree (hk 8846)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from research.fib_reaction import config as C
from research.fib_reaction.run import (
    FROZEN_FILES,
    HYPOTHESIS_ID,
    canonical_manifest_sha,
    frozen_code_hashes,
    required_periods,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "research" / "fib_reaction"
MANIFEST = ROOT / "research/experiments/manifests/hk-8846-fib-reaction.json"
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


def test_the_manifest_carries_exactly_the_config_constants():
    hashes = _manifest()["hashes"]
    assert hashes["rule_constants"] == C.constants_line()
    assert (
        hashes["rule_constants_sha256"]
        == hashlib.sha256(C.constants_line().encode()).hexdigest()
    )


def test_the_dataset_pin_covers_every_symbol_and_month_the_windows_read():
    hashes = _manifest()["hashes"]
    data = PACKAGE / "data_manifest.json"
    assert hashes["dataset_manifest_file_sha256"] == _sha(data)
    pinned = json.loads(data.read_text())
    assert sorted(pinned["symbols"]) == sorted(C.SYMBOLS)
    for sym in C.SYMBOLS:
        assert sorted(pinned["symbols"][sym]) == required_periods()


def test_the_registry_holds_this_manifest_and_windows_do_not_overlap():
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    entry = next(h for h in registry["hypotheses"] if h["id"] == HYPOTHESIS_ID)
    assert entry["manifest_sha256"] == canonical_manifest_sha(MANIFEST)
    assert entry["k"] == len(entry["test_looks"])
    assert C.EXPLORE_END <= C.TEST_START
    splits = _manifest()["splits"]
    assert splits["test"]["period"] == [C.TEST_START, "2026-06-30"]


def test_the_test_window_is_only_read_by_the_registered_test_look():
    """No other module of the package names the test window."""

    for path in PACKAGE.glob("*.py"):
        if path.name in {"config.py", "run.py"}:
            continue
        assert "TEST_START" not in path.read_text(), path.name
    run_text = (PACKAGE / "run.py").read_text()
    assert run_text.count("C.TEST_START") == 2  # the look itself, and the dataset pin

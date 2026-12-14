"""Pipelines: counts, exploration, the single test look (hk 8853).

``explore`` runs every arm on the exploration window. ``test_look`` runs the frozen
rules once on the test window and refuses to run a second time on the host. The
legs, levels, bars and the data pin come from the frozen hk 8846 package
(``research.fib_reaction``) and are imported, not copied.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from research.fib_reaction.bars import epoch, load_all_bars
from research.fib_reaction.events import level_of  # noqa: F401  (pinned dependency)
from research.fib_reaction.legs import build_legs
from research.fib_reaction.run import (
    canonical,
    canonical_manifest_sha,
    file_sha256,
    verify_dataset,
)

from . import config as C
from . import stats as S
from .entries import evaluate_signal, long_bars

FROZEN_FILES = ("config.py", "entries.py", "stats.py", "run.py")
PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parents[1]
FIB_PACKAGE = REPO / "research" / "fib_reaction"
DEPENDENCIES = {
    "fib_reaction_config": FIB_PACKAGE / "config.py",
    "fib_reaction_bars": FIB_PACKAGE / "bars.py",
    "fib_reaction_legs": FIB_PACKAGE / "legs.py",
    "fib_reaction_events": FIB_PACKAGE / "events.py",
    "binance_archive_reader": REPO / "research" / "binance_archive" / "reader.py",
}
DATA_MANIFEST = FIB_PACKAGE / "data_manifest.json"
HYPOTHESIS_ID = "HK-8853-entry-confirm"
META_COLUMNS = [
    "symbol",
    "tf",
    "leg_id",
    "direction",
    "set",
    "ratio",
    "conf_t",
    "status",
    "k_status",
]


def frozen_code_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest()
        for name in FROZEN_FILES
    }


def dependency_hashes() -> dict[str, str]:
    return {k: file_sha256(p) for k, p in DEPENDENCIES.items()}


def _set_ratios() -> list[tuple[str, float]]:
    return [("F", r) for r in C.FIB] + [("C", r) for r in C.CONTROL]


def build_signals(
    root: Path, start: str, end: str
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """One row per valid (leg, level, set) signal of the window, plus an audit."""

    rows: list[dict] = []
    audit: dict[str, Any] = {}
    for sym in C.SYMBOLS:
        for tf, series in load_all_bars(root, sym, start, end).items():
            legs, cnt = build_legs(series)
            legs = [lg for lg in legs if lg.conf_end_t >= series.window_start]
            frames = {1: long_bars(series, 1), -1: long_bars(series, -1)}
            reasons: Counter = Counter()
            for leg in legs:
                lb = frames[leg.direction]
                for s, ratio in _set_ratios():
                    row, reason = evaluate_signal(lb, leg, ratio)
                    reasons[f"{s}/{reason}"] += 1
                    if row is None:
                        continue
                    row.update(
                        symbol=sym,
                        tf=tf,
                        leg_id=leg.leg_id,
                        direction=leg.direction,
                        set=s,
                        ratio=ratio,
                        conf_t=leg.conf_end_t,
                    )
                    rows.append(row)
            audit[f"{tf}/{sym}"] = {
                "legs_in_window": len(legs),
                "legs_built": dict(cnt),
                "signals": dict(sorted(reasons.items())),
            }
    return pd.DataFrame(rows), audit


def explore(root: Path) -> dict[str, Any]:
    events, audit = build_signals(root, C.EXPLORE_START, C.EXPLORE_END)
    cut = epoch(C.DESIGN_END)
    halves = {
        "design": S.analyze(events[events["conf_t"] < cut]),
        "replicate": S.analyze(events[events["conf_t"] >= cut]),
    }
    return {
        "window": [C.EXPLORE_START, C.EXPLORE_END],
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "all": S.analyze(events),
        "halves": halves,
        "audit": audit,
    }


# -------------------------------------------------------- registration
def verify_registration(
    root: Path,
    manifest_path: Path,
    registry_path: Path,
    *,
    allow_counted: bool = False,
) -> str:
    """Refuse to run unless the code, data and manifest are the registered ones."""

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("hypothesis_id") != HYPOTHESIS_ID
        or manifest.get("status") != "sealed"
    ):
        raise RuntimeError("manifest is not the sealed manifest of this hypothesis")
    sha = canonical_manifest_sha(manifest_path)
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    entry = next((h for h in registry["hypotheses"] if h["id"] == HYPOTHESIS_ID), None)
    if entry is None or entry["manifest_sha256"] != sha:
        raise RuntimeError("the registry does not hold this manifest hash")
    if entry["test_looks"] and not allow_counted:
        raise RuntimeError("the registry already counts a look for this hypothesis")
    hashes = manifest["hashes"]
    code = frozen_code_hashes()
    for name in FROZEN_FILES:
        if hashes[f"code_{name.removesuffix('.py')}_sha256"] != code[name]:
            raise RuntimeError(f"frozen code changed since registration: {name}")
    for key, value in dependency_hashes().items():
        if hashes[f"dep_{key}_sha256"] != value:
            raise RuntimeError(f"a frozen hk 8846 dependency changed: {key}")
    if hashes["rule_constants"] != C.constants_line():
        raise RuntimeError("rule constants differ from the manifest")
    if hashes["dataset_manifest_file_sha256"] != file_sha256(DATA_MANIFEST):
        raise RuntimeError("the pinned dataset manifest is not the registered one")
    verify_dataset(root, DATA_MANIFEST)
    return sha


def test_look(
    root: Path, out: Path, manifest_path: Path, registry_path: Path
) -> dict[str, Any]:
    """Claim one look per registered manifest on this host before reading test bars."""

    sha = verify_registration(root, manifest_path, registry_path)
    claims = Path.home() / ".local/state/entry-confirm/test-looks"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    guard = claims / f"{sha}.claim"
    try:
        with guard.open("x", encoding="utf-8") as claim:
            claim.write(datetime.now(UTC).isoformat() + "\n")
            claim.flush()
            os.fsync(claim.fileno())
    except FileExistsError as exc:
        raise RuntimeError("the test window was already opened") from exc
    dir_fd = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    events, audit = build_signals(root, C.TEST_START, C.TEST_END)
    results = {
        "manifest_sha256": sha,
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "dependency_sha256": dependency_hashes(),
        "window": [C.TEST_START, C.TEST_END],
        "test": S.analyze(events),
        "audit": audit,
    }
    out.write_bytes(canonical(results))
    return results

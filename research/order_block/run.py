"""Pipelines: counts, exploration, the single sealed test look (hk 8862).

``counts`` never resolves an outcome: it only reports blocks, candidates and skips.
``explore`` runs every arm on the exploration window. ``test_look`` runs the frozen
rules once on the test window and refuses to run a second time on the host. The
bars, pivots and the data pin come from the frozen hk 8846 package
(``research.fib_reaction``) and are imported, not copied.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from research.fib_reaction.bars import epoch
from research.fib_reaction.run import (
    canonical,
    canonical_manifest_sha,
    file_sha256,
    verify_dataset,
)

from . import config as C
from . import stats as S
from .data import load_symbol
from .detect import find_candidates
from .sim import rule_state, simulate

FROZEN_FILES = ("config.py", "data.py", "detect.py", "sim.py", "stats.py", "run.py")
PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parents[1]
FIB_PACKAGE = REPO / "research" / "fib_reaction"
DEPENDENCIES = {
    "fib_reaction_config": FIB_PACKAGE / "config.py",
    "fib_reaction_bars": FIB_PACKAGE / "bars.py",
    "fib_reaction_legs": FIB_PACKAGE / "legs.py",
    "fib_reaction_run": FIB_PACKAGE / "run.py",
    "binance_archive_reader": REPO / "research" / "binance_archive" / "reader.py",
}
DATA_MANIFEST = FIB_PACKAGE / "data_manifest.json"
HYPOTHESIS_ID = "HK-8862-order-block"
ROW_COLUMNS = [
    "symbol",
    "tf",
    "kind",
    "sign",
    "anchor",
    "week",
    "swept",
    "at_channel",
    "formed_t",
    "state",
    "retest",
    "deepest",
    "stopped",
    "t1",
    "exit",
    "gross_R",
    "net_R",
    "amb_fill_stop",
    "amb_fill_target",
    "amb_stop_target",
    "amb_t1_stop",
]


def frozen_code_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest()
        for name in FROZEN_FILES
    }


def dependency_hashes() -> dict[str, str]:
    return {k: file_sha256(p) for k, p in DEPENDENCIES.items()}


# ------------------------------------------------------------- pipelines
def counts(root: Path, start: str, end: str) -> dict[str, Any]:
    """Blocks, candidates and skips per timeframe/symbol. No outcome is resolved."""

    out: dict[str, Any] = {"window": [start, end], **{tf: {} for tf in C.TIMEFRAMES}}
    for sym in C.SYMBOLS:
        series_by_tf, _ = load_symbol(root, sym, start, end)
        for tf, series in series_by_tf.items():
            _, _, skips = find_candidates(series)
            out[tf][sym] = dict(sorted(skips.items()))
    return out


def build_rows(root: Path, start: str, end: str) -> tuple[pd.DataFrame, dict[str, Any]]:
    rows: list[dict] = []
    audit: dict[str, Any] = {}
    for sym in C.SYMBOLS:
        series_by_tf, minutes = load_symbol(root, sym, start, end)
        views = {1: minutes.view(1), -1: minutes.view(-1)}
        for tf, series in series_by_tf.items():
            e_list, c_list, skips = find_candidates(series)
            tf_views = {
                s: (
                    (series.o, series.h, series.lo, series.c)
                    if s > 0
                    else (-series.o, -series.lo, -series.h, -series.c)
                )
                for s in (1, -1)
            }
            for cand in e_list + c_list:
                start_m = (cand.formed_t - minutes.t0) // 60
                res = simulate(views[cand.sign], cand, start_m, series.minutes)
                if res["status"] != "ok":
                    skips[f"{cand.kind}/{res['status']}"] += 1
                    skips[f"{cand.kind}/candidate"] -= 1
                    continue
                rows.append(
                    {
                        "symbol": cand.symbol,
                        "tf": cand.tf,
                        "kind": cand.kind,
                        "sign": cand.sign,
                        "anchor": cand.anchor,
                        "week": cand.week,
                        "swept": cand.swept,
                        "at_channel": cand.at_channel,
                        "formed_t": cand.formed_t,
                        "state": rule_state(tf_views[cand.sign], cand),
                        **{
                            k: res[k]
                            for k in (
                                "retest",
                                "deepest",
                                "stopped",
                                "t1",
                                "exit",
                                "gross_R",
                                "net_R",
                                "amb_fill_stop",
                                "amb_fill_target",
                                "amb_stop_target",
                                "amb_t1_stop",
                            )
                        },
                    }
                )
            audit[f"{tf}/{sym}"] = dict(sorted(skips.items()))
    return pd.DataFrame(rows, columns=ROW_COLUMNS), audit


def explore(root: Path) -> dict[str, Any]:
    rows, audit = build_rows(root, C.EXPLORE_START, C.EXPLORE_END)
    cut = epoch(C.DESIGN_END)
    halves = {
        "design": S.analyze(rows[rows["formed_t"] < cut]),
        "replicate": S.analyze(rows[rows["formed_t"] >= cut]),
    }
    return {
        "window": [C.EXPLORE_START, C.EXPLORE_END],
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "all": S.analyze(rows),
        "halves": halves,
        "audit": audit,
    }


# -------------------------------------------------------- registration
def verify_registration(
    root: Path,
    manifest_path: Path,
    registry_path: Path,
    data_manifest: Path,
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
            raise RuntimeError(f"a hk 8846 dependency changed: {key}")
    if hashes["rule_constants"] != C.constants_line():
        raise RuntimeError("rule constants differ from the manifest")
    if hashes["dataset_manifest_file_sha256"] != file_sha256(data_manifest):
        raise RuntimeError("the pinned dataset manifest is not the registered one")
    verify_dataset(root, data_manifest)
    return sha


def test_look(
    root: Path,
    out: Path,
    manifest_path: Path,
    registry_path: Path,
    data_manifest: Path,
) -> dict[str, Any]:
    """Claim one look per registered manifest on this host before reading test bars."""

    sha = verify_registration(root, manifest_path, registry_path, data_manifest)
    claims = Path.home() / ".local/state/order-block/test-looks"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    guard = claims / f"{sha}.claim"
    try:
        with guard.open("x", encoding="utf-8") as claim:
            claim.write(datetime.now(UTC).isoformat() + "\n")
            claim.flush()
            os.fsync(claim.fileno())
    except FileExistsError as exc:
        raise RuntimeError("the sealed test window was already opened") from exc
    dir_fd = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    rows, audit = build_rows(root, C.TEST_START, C.TEST_END)
    results = {
        "manifest_sha256": sha,
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "window": [C.TEST_START, C.TEST_END],
        "test": S.analyze(rows),
        "audit": audit,
    }
    out.write_bytes(canonical(results))
    return results

"""Pipelines: counts, exploration, the single sealed test look (hk 8846).

``counts`` never resolves an outcome: it only reports legs and level entries.
``explore`` runs every arm on the exploration window. ``test_look`` runs the
frozen rules once on the sealed window and refuses to run a second time on the
host. The test window is never read by anything else in this package.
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

from . import config as C
from . import stats as S
from .bars import epoch, load_all_bars
from .events import leg_entries, leg_events
from .legs import build_legs

FROZEN_FILES = ("config.py", "bars.py", "legs.py", "events.py", "stats.py", "run.py")
PACKAGE = Path(__file__).resolve().parent
HYPOTHESIS_ID = "HK-8846-fib-reaction"
EVENT_COLUMNS = [
    "symbol",
    "tf",
    "leg_id",
    "direction",
    "arm",
    "ratio",
    "entry_t",
    "conf_t",
    "week",
    "size_atr",
    "outcome",
    "fwd_atr",
]


def frozen_code_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest()
        for name in FROZEN_FILES
    }


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical(obj: Any) -> bytes:
    return (
        json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"
    ).encode()


# --------------------------------------------------------------- data pin
def archive_records(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Last ``klines_1m`` manifest record per (symbol, period) in the artifact root."""

    records: dict[tuple[str, str], dict[str, Any]] = {}
    for line in (root / "binance" / "manifest.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row.get("kind") == "klines_1m":
            records[(row["symbol"], row["period"])] = row
    return records


def required_periods() -> list[str]:
    first = pd.Timestamp(
        epoch(C.EXPLORE_START) - C.WARMUP_DAYS * 86400, unit="s", tz="UTC"
    )
    last = pd.Timestamp(epoch(C.TEST_END) - 1, unit="s", tz="UTC")
    return [p.strftime("%Y-%m") for p in pd.period_range(first, last, freq="M")]


def build_data_manifest(root: Path) -> dict[str, Any]:
    records = archive_records(root)
    out: dict[str, Any] = {}
    for sym in C.SYMBOLS:
        out[sym] = {}
        for period in required_periods():
            rec = records.get((sym, period))
            if rec is None:
                raise RuntimeError(f"archive missing {sym} {period}")
            out[sym][period] = {
                "sha256": rec["sha256"],
                "rows": rec["rows"],
                "bytes": rec["bytes"],
            }
    return {
        "dataset": "fib-reaction-binance-spot-1m",
        "manifest_format": "fib-reaction-data/v1",
        "source": "https://data.binance.vision/data/spot/monthly/klines/<SYMBOL>/1m/ (public, checksum-verified by research.binance_archive)",
        "coverage_notes": [
            "A missing minute makes its 1h/4h bar unknown; bars are never filled.",
            "Symbols are a fixed list chosen before any result was read.",
        ],
        "periods": required_periods(),
        "symbols": out,
    }


def verify_dataset(root: Path, data_manifest: Path) -> None:
    pinned = json.loads(data_manifest.read_text())["symbols"]
    records = archive_records(root)
    for sym, periods in pinned.items():
        for period, entry in periods.items():
            rec = records.get((sym, period))
            if rec is None or rec["sha256"] != entry["sha256"]:
                raise RuntimeError(
                    f"dataset differs from the pinned manifest: {sym} {period}"
                )


# ------------------------------------------------------------- pipelines
def _window_legs(series) -> tuple[list, Counter]:
    legs, counts = build_legs(series)
    legs = [lg for lg in legs if lg.conf_end_t >= series.window_start]
    counts["legs_in_window"] = len(legs)
    return legs, counts


def counts(root: Path, start: str, end: str) -> dict[str, Any]:
    """Legs and entries per timeframe/symbol. No outcome is resolved or printed."""

    out: dict[str, Any] = {"window": [start, end], **{tf: {} for tf in C.TIMEFRAMES}}
    for sym in C.SYMBOLS:
        for tf, series in load_all_bars(root, sym, start, end).items():
            legs, cnt = _window_legs(series)
            skips: Counter = Counter()
            for leg in legs:
                _, s = leg_entries(series, leg)
                skips.update(s)
            out[tf][sym] = {"legs": dict(cnt), "entries": dict(sorted(skips.items()))}
    return out


def build_events(
    root: Path, start: str, end: str
) -> tuple[pd.DataFrame, dict[str, int], dict[str, Any]]:
    rows: list[dict] = []
    legs_by_tf: dict[str, int] = dict.fromkeys(C.TIMEFRAMES, 0)
    audit: dict[str, Any] = {}
    for sym in C.SYMBOLS:
        for tf, series in load_all_bars(root, sym, start, end).items():
            legs, cnt = _window_legs(series)
            skips: Counter = Counter()
            for leg in legs:
                got, s = leg_events(series, leg)
                rows += got
                skips.update(s)
            legs_by_tf[tf] += len(legs)
            audit[f"{tf}/{sym}"] = {
                "legs": dict(cnt),
                "entries": dict(sorted(skips.items())),
            }
    events = pd.DataFrame(rows, columns=EVENT_COLUMNS)
    return events, legs_by_tf, audit


def explore(root: Path) -> dict[str, Any]:
    events, legs_by_tf, audit = build_events(root, C.EXPLORE_START, C.EXPLORE_END)
    cut = epoch(C.DESIGN_END)
    halves = {}
    for name, sel in (
        ("design", events["conf_t"] < cut),
        ("replicate", events["conf_t"] >= cut),
    ):
        sub = events[sel]
        legs_half = {
            tf: int(sub[sub["tf"] == tf]["leg_id"].nunique()) for tf in C.TIMEFRAMES
        }
        halves[name] = S.analyze(sub, legs_half)
    return {
        "window": [C.EXPLORE_START, C.EXPLORE_END],
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "all": S.analyze(events, legs_by_tf),
        "halves": halves,
        "audit": audit,
    }


# -------------------------------------------------------- registration
def canonical_manifest_sha(manifest_path: Path) -> str:
    obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    claims = Path.home() / ".local/state/fib-reaction/test-looks"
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
    events, legs_by_tf, audit = build_events(root, C.TEST_START, C.TEST_END)
    results = {
        "manifest_sha256": sha,
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "window": [C.TEST_START, C.TEST_END],
        "test": S.analyze(events, legs_by_tf),
        "audit": audit,
    }
    out.write_bytes(canonical(results))
    return results

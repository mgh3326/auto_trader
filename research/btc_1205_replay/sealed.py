"""Guard for hk 6024's sealed test window (hk 8591).

hk 6024 registered its test window as 2026-11-30 .. 2026-12-13 (UTC dates) and
sealed it: the one test look is opened on or after 2026-12-15T01:00Z, by
``research.upbit_book_replay.cli test``. 2026-12-05 is inside that window, so
nothing in this package may read a recorder file of any day from
``SEALED_FROM`` on. ``guarded_iter_market`` is the only way this package reads
recordings, and it refuses before the first ``open``.

The registry entry is read here only to report its look count; nothing writes
to it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from research.upbit_book_replay.records import Event, day_range, iter_market

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = REPO_ROOT / "research/experiments/registry.json"
HYPOTHESIS_ID = "HK-6024"

#: First UTC day of the sealed test window. Every later day is refused too.
SEALED_FROM = date(2026, 11, 30)
SEALED_TO = date(2026, 12, 13)


class SealedWindowError(RuntimeError):
    """A day inside (or after the start of) hk 6024's sealed window was asked for."""


def is_sealed(day: date) -> bool:
    return day >= SEALED_FROM


def assert_unsealed(days: list[date]) -> None:
    bad = [d.isoformat() for d in days if is_sealed(d)]
    if bad:
        raise SealedWindowError(
            f"hk 6024 sealed window starts {SEALED_FROM}: refusing recorder days {bad[:3]}"
        )


def guarded_iter_market(
    root: Path, market: str, days: list[date], missing: list[str]
) -> Iterator[Event]:
    """``records.iter_market`` that refuses a sealed day before any file is opened."""
    assert_unsealed(days)
    yield from iter_market(root, market, days, missing)


def unsealed_days(first: date, last: date) -> list[date]:
    days = day_range(first, last)
    assert_unsealed(days)
    return days


def _canonical_sha256(obj: object) -> str:
    # same canonical text as scripts/ci/experiment_registry_lint.canonical_sha256
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def registry_state() -> dict:
    """``{id, status, k, looks, manifest_sha256, manifest_canonical_sha256}`` for HK-6024."""
    data = json.loads(REGISTRY.read_text())
    entry = next(h for h in data["hypotheses"] if h["id"] == HYPOTHESIS_ID)
    manifest = json.loads((REPO_ROOT / entry["manifest"]).read_text())
    return {
        "id": entry["id"],
        "status": entry["status"],
        "k": entry["k"],
        "looks": len(entry.get("test_looks") or []),
        "manifest_sha256": entry["manifest_sha256"],
        "manifest_canonical_sha256": _canonical_sha256(manifest),
    }


def frozen_hashes_hold() -> list[str]:
    """Names of frozen hk 6024 files whose sha256 no longer matches the manifest."""
    entry = next(
        h
        for h in json.loads(REGISTRY.read_text())["hypotheses"]
        if h["id"] == HYPOTHESIS_ID
    )
    manifest = json.loads((REPO_ROOT / entry["manifest"]).read_text())
    base = REPO_ROOT / "research/upbit_book_replay"
    changed = []
    for key, want in manifest["hashes"].items():
        if not (key.startswith("frozen_") and key.endswith("_sha256")):
            continue
        name = key[len("frozen_") : -len("_sha256")]
        name = (
            name[: -len("_py")] + ".py"
            if name.endswith("_py")
            else name[: -len("_md")] + ".md"
        )
        if hashlib.sha256((base / name).read_bytes()).hexdigest() != want:
            changed.append(name)
    return changed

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

import gzip
import hashlib
import io
import json
import os
import stat
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

from research.upbit_book_replay.records import (
    NS,
    Event,
    RecordError,
    day_range,
    decode_line,
)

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


def _open_at(parent_fd: int, name: str, *, directory: bool) -> int:
    """Open ``name`` relative to ``parent_fd`` without following a link at that component."""
    if Path(name).name != name or name in {"", ".", ".."}:
        raise SealedWindowError(
            f"recorder path must stay in the requested day: {name!r}"
        )
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else 0)
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except (
        OSError
    ) as exc:  # ELOOP / ENOTDIR: a link or non-directory where none belongs
        raise SealedWindowError(
            f"recorder path component {name!r} is a link or not a directory/file: {exc}"
        ) from exc


def _verified_bytes(root: Path, market: str, day: date) -> tuple[str, bytes] | None:
    """Bytes of the approved recorder file of ``day``, or None if the day has no file.

    The path is walked with directory descriptors: ``root`` is opened once, then ``upbit``,
    then the requested day's folder, then the file, each relative to the descriptor of the
    previous, verified component with ``O_NOFOLLOW``. No pathname is ever resolved as a
    whole, so no ancestor swapped for a link can redirect the read; a swap before a
    component is opened is refused, a swap after it is opened cannot change what that
    descriptor points to. The final descriptor must be a regular file with a single hard
    link (a link to another recording is refused). Replay and hashing both use these bytes;
    the file is never opened again."""
    fds: list[int] = []
    try:
        fds.append(os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY))
        try:
            fds.append(_open_at(fds[-1], "upbit", directory=True))
            fds.append(_open_at(fds[-1], day.isoformat(), directory=True))
        except FileNotFoundError:
            return None
        for name in (f"{market}.jsonl.gz", f"{market}.jsonl"):
            try:
                fd = _open_at(fds[-1], name, directory=False)
            except FileNotFoundError:
                continue
            fds.append(fd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise SealedWindowError(
                    f"recorder file is not a regular single-link file (hard link?): {name}"
                )
            with os.fdopen(fd, "rb", closefd=False) as fh:
                return name, fh.read()
        return None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def guarded_iter_market(
    root: Path,
    market: str,
    days: list[date],
    missing: list[str],
    hashes: dict[str, str] | None = None,
) -> Iterator[Event]:
    """Events of ``market`` over ``days`` in file order (same gap rule as
    ``records.iter_market``), refusing a sealed day before any file is opened and reading
    each file once from a verified handle. ``hashes`` receives the sha256 of exactly the
    bytes decoded."""
    assert_unsealed(days)
    for d in days:
        got = _verified_bytes(root, market, d)
        if got is None:
            missing.append(d.isoformat())
            start = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) * NS
            yield Event("gap", market, start, reason="missing_file")
            continue
        name, data = got
        if hashes is not None:
            hashes[d.isoformat()] = hashlib.sha256(data).hexdigest()
        stream = (
            gzip.GzipFile(fileobj=io.BytesIO(data))
            if name.endswith(".gz")
            else io.BytesIO(data)
        )
        with stream as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    yield decode_line(line)
                except RecordError as exc:
                    raise RecordError(
                        f"{d.isoformat()}/{name} line {n}: {exc}"
                    ) from exc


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

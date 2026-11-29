"""Read-only run of the KR disclosure-HOLD study.

    python -m research.kr_disclosure_hold.run --window design --out /abs/path/outside/repo.json
    python -m research.kr_disclosure_hold.run --window test   --out /abs/path/outside/repo.json

``--dry-run`` checks the pre-registration and prints the plan without reading the database.
The test window is refused unless the registry holds a test look for this manifest hash
(append the look and bump ``k`` in the same commit before running).

Inside the pi api container: ``docker exec <api> python -m research.kr_disclosure_hold.run ...``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import socket
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from research.kr_disclosure_hold import spec
from research.kr_disclosure_hold.arms import run_study
from research.kr_disclosure_hold.data import canonical_json, load_inputs

REPO_ROOT = Path(__file__).resolve().parents[2]


class GuardError(RuntimeError):
    """The run is refused before any data is read."""


def _load_json(relpath: str) -> dict[str, Any]:
    return json.loads((REPO_ROOT / relpath).read_text(encoding="utf-8"))


def manifest_sha256(manifest: dict[str, Any]) -> str:
    """Same identity as ``scripts/ci/experiment_registry_lint.py --print-hash``."""
    return hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()


def registry_entry() -> dict[str, Any]:
    registry = _load_json(spec.REGISTRY_RELPATH)
    for item in registry["hypotheses"]:
        if item["id"] == spec.HYPOTHESIS_ID:
            return item
    raise GuardError(f"{spec.HYPOTHESIS_ID} is not registered")


def check_registration() -> str:
    """Manifest hash must match the registry; returns that hash.

    Manifest v1 (intraday bars) is superseded by manifest v2 (daily bars, hk 7355)
    before any test look was made. The registry's current manifest is v2, so this
    v1 guard refuses; the v2 CLI is ``research.kr_disclosure_hold.v2_run``.
    """
    if registry_entry().get("manifest") != spec.MANIFEST_RELPATH:
        raise GuardError(
            "superseded: the registry's current manifest is v2 (daily bars); "
            "run research.kr_disclosure_hold.v2_run"
        )
    manifest = _load_json(spec.MANIFEST_RELPATH)
    digest = manifest_sha256(manifest)
    entry = registry_entry()
    if entry["manifest_sha256"] != digest:
        raise GuardError("manifest hash differs from the registry entry")
    return digest


def _overlaps(window: tuple[date, date], other: tuple[str, str]) -> bool:
    lo, hi = date.fromisoformat(other[0]), date.fromisoformat(other[1])
    return window[0] <= hi and lo <= window[1]


def check_test_window(window: tuple[date, date], digest: str) -> None:
    """A window that overlaps the sealed test period needs a registered look for this manifest."""
    if not _overlaps(window, spec.TEST_WINDOW):
        return
    looks = registry_entry().get("test_looks", [])
    if not looks or looks[-1].get("manifest_sha256") != digest:
        raise GuardError(
            "test window refused: append a test look for this manifest hash to the registry first"
        )


def resolve_window(name: str, start: str | None, end: str | None) -> tuple[date, date]:
    if start or end:
        if not (start and end):
            raise GuardError("--start and --end must be given together")
        window = (date.fromisoformat(start), date.fromisoformat(end))
    elif name == "design":
        window = (
            date.fromisoformat(spec.DESIGN_WINDOW[0]),
            date.fromisoformat(spec.DESIGN_WINDOW[1]),
        )
    elif name == "test":
        window = (
            date.fromisoformat(spec.TEST_WINDOW[0]),
            date.fromisoformat(spec.TEST_WINDOW[1]),
        )
    else:
        raise GuardError("unknown window")
    if window[0] > window[1]:
        raise GuardError("window start is after its end")
    return window


def check_out_path(out: Path) -> Path:
    resolved = out.expanduser().resolve()
    if not resolved.is_absolute():
        raise GuardError("--out must be an absolute path")
    if REPO_ROOT in resolved.parents or resolved == REPO_ROOT:
        raise GuardError("--out must be outside the repository")
    if resolved.exists():
        raise GuardError("--out exists; write-once output is refused")
    return resolved


def code_sha() -> str:
    """Code SHA of the run: ``AT_CODE_SHA`` when the caller passes it (the image has no .git)."""
    import os

    pinned = os.environ.get("AT_CODE_SHA", "").strip()
    if pinned:
        return pinned
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _summary(report: dict[str, Any]) -> str:
    lines = []
    for leg, body in report["study"]["legs"].items():
        arms = body["arms"]
        lines.append(
            f"{leg}: verdict={body['verdict']} candidates={body['candidates']} "
            f"filled={body['filled']} skipped={body['skipped']['n']} "
            f"median_net A={arms['A_price_only']['median_net']} "
            f"B={arms['B_price_plus_hold']['median_net']} "
            f"C={arms['C_matched_price_filter']['median_net']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--window", choices=("design", "test"), default="design")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="check the registration and print the plan only",
    )
    args = parser.parse_args(argv)
    try:
        digest = check_registration()
        window = resolve_window(args.window, args.start, args.end)
        check_test_window(window, digest)
        plan = {
            "spec_id": spec.SPEC_ID,
            "hypothesis_id": spec.HYPOTHESIS_ID,
            "manifest_sha256": digest,
            "window": [window[0].isoformat(), window[1].isoformat()],
            "touches_test_window": _overlaps(window, spec.TEST_WINDOW),
            "code_sha": code_sha(),
            "host": socket.gethostname(),
        }
        if args.dry_run:
            print(json.dumps({"dry_run": True, **plan}, ensure_ascii=False, indent=2))
            return 0
        if args.out is None:
            raise GuardError("--out is required for a real run")
        out_path = check_out_path(args.out)
    except GuardError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3

    from app.services.market_events.session_calendar import is_trading_session

    loaded = asyncio.run(load_inputs(window, is_trading_session))
    study = run_study(loaded.study)
    document = {
        **plan,
        "generated_at": datetime.now(UTC).isoformat(),
        "row_counts": loaded.row_counts,
        "input_sha256": loaded.input_sha256,
        "study": study,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("x", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")
    print(_summary(document))
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Read-only run of the KR disclosure-HOLD v2 study (daily bars, manifest v2, hk 7355).

    python -m research.kr_disclosure_hold.v2_run --dry-run --window design
    python -m research.kr_disclosure_hold.v2_run --window design --out /abs/path/outside/repo.json
    python -m research.kr_disclosure_hold.v2_run --window test   --out /abs/path/outside/repo.json

``--dry-run`` checks the registration and the pre-registration pin and prints the plan
without reading the database. The test window is refused unless the registry holds a
test look for this manifest hash (append the look and bump ``k`` in the same commit
before running). Exit codes: 0 ok, 3 refused before any read.

Inside the pi api container: ``docker exec <api> python -m research.kr_disclosure_hold.v2_run ...``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import socket
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.run import (
    GuardError,
    _load_json,
    _overlaps,
    check_out_path,
    code_sha,
    manifest_sha256,
    registry_entry,
)
from research.kr_disclosure_hold.v2_data import load_inputs_v2, read_plan
from research.kr_disclosure_hold.v2_engine import run_study

REPO_ROOT = Path(__file__).resolve().parents[2]


def prereg_sha256() -> str:
    return hashlib.sha256((REPO_ROOT / spec.PREREG_V2_RELPATH).read_bytes()).hexdigest()


def check_registration_v2() -> str:
    """Registry points at this manifest; hash, version, and pre-registration pin agree."""
    manifest = _load_json(spec.MANIFEST_RELPATH_V2)
    digest = manifest_sha256(manifest)
    entry = registry_entry()
    if entry.get("manifest") != spec.MANIFEST_RELPATH_V2:
        raise GuardError("the registry's current manifest is not the v2 daily manifest")
    if entry.get("manifest_sha256") != digest:
        raise GuardError("manifest hash differs from the registry entry")
    previous = entry.get("previous_manifest_sha256") or []
    if manifest.get("version") != len(previous) + 1:
        raise GuardError("manifest version does not match its previous hashes")
    if manifest["hashes"]["prereg_doc_sha256"] != prereg_sha256():
        raise GuardError("the pre-registration file differs from the manifest pin")
    return digest


def check_test_window_v2(window: tuple[date, date], digest: str) -> None:
    """A window that overlaps the sealed test period needs a registered look for this manifest."""
    if not _overlaps(window, spec.TEST_WINDOW):
        return
    looks = registry_entry().get("test_looks", [])
    if not looks or looks[-1].get("manifest_sha256") != digest:
        raise GuardError(
            "test window refused: append a test look for this manifest hash to the registry first"
        )


def resolve_window_v2(
    name: str, start: str | None, end: str | None
) -> tuple[date, date]:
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


def _summary(report: dict[str, Any]) -> str:
    primary = format(spec.PRIMARY_COST, "f")
    lines = []
    for leg, horizons in report["study"]["legs"].items():
        for horizon, body in horizons.items():
            arms = body["by_cost"][primary]["arms"]
            lines.append(
                f"{leg} h={horizon}: verdict={body['verdict']} covered={body['candidates_covered']} "
                f"not_collected={body['not_collected']} filled={body['filled']} "
                f"skipped={body['by_cost'][primary]['skipped']['n']} "
                f"median_net(40bp) A={arms[spec.ARM_A]['median_net']} "
                f"B={arms[spec.ARM_B]['median_net']} C={arms[spec.ARM_C]['median_net']}"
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
        digest = check_registration_v2()
        window = resolve_window_v2(args.window, args.start, args.end)
        check_test_window_v2(window, digest)
        plan = {
            "spec_id": spec.SPEC_ID_V2,
            "hypothesis_id": spec.HYPOTHESIS,
            "manifest_sha256": digest,
            "prereg_sha256": prereg_sha256(),
            "window": [window[0].isoformat(), window[1].isoformat()],
            "touches_test_window": _overlaps(window, spec.TEST_WINDOW),
            "read_through": read_plan(window)[0].isoformat(),
            "label_limit": (
                read_plan(window)[1].isoformat() if read_plan(window)[1] else None
            ),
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

    loaded = asyncio.run(load_inputs_v2(window, is_trading_session))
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

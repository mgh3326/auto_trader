"""Manual read-only runner for the registered 2024 KR design window.

Run inside the pi ``at-api`` container. The command has no test-window option;
2025+ data is rejected by the loader.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from research.kr_sector_rs import spec
from research.kr_sector_rs.data import load_inputs
from research.kr_sector_rs.engine import run_study

REPO_ROOT = Path(__file__).resolve().parents[2]


class GuardError(RuntimeError):
    """The preregistration or requested run does not satisfy the frozen scope."""


def _canonical_hash(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def check_registration() -> str:
    manifest = json.loads((REPO_ROOT / spec.MANIFEST_PATH).read_text(encoding="utf-8"))
    registry = json.loads((REPO_ROOT / spec.REGISTRY_PATH).read_text(encoding="utf-8"))
    digest = _canonical_hash(manifest)
    entry = next(
        (row for row in registry["hypotheses"] if row["id"] == spec.HYPOTHESIS_ID),
        None,
    )
    if entry is None or entry["manifest_sha256"] != digest:
        raise GuardError("manifest hash does not match the registered hypothesis")
    if entry["k"] != 0 or entry["test_looks"]:
        raise GuardError("the design runner requires k=0 and no registered test looks")
    if manifest["status"] != "draft":
        raise GuardError("the design runner requires the draft manifest")
    return digest


def _out_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if REPO_ROOT == resolved or REPO_ROOT in resolved.parents:
        raise GuardError("output must be outside the repository")
    if resolved.exists():
        raise GuardError("output exists; this runner writes each artifact once")
    return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", choices=("design",), default="design")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        digest = check_registration()
        plan = {
            "spec_id": spec.SPEC_ID,
            "hypothesis_id": spec.HYPOTHESIS_ID,
            "manifest_sha256": digest,
            "window": [spec.DESIGN_START.isoformat(), spec.DESIGN_END.isoformat()],
            "window_kind": "design_only_no_verdict",
            "sealed_2025_plus_read": False,
            "transaction": "REPEATABLE READ READ ONLY; statement_timeout=120s",
            "sources": [
                "research.kr_candles_1m (KRX, KRX_REGULAR)",
                "public.kr_candles_1d (KRX, first_received_at required for features)",
                "public.kr_symbol_universe + public.symbol_sectors",
            ],
        }
        if args.dry_run:
            print(json.dumps({"dry_run": True, **plan}, ensure_ascii=False, indent=2))
            return 0
        if args.out is None:
            raise GuardError("--out is required for a database read")
        out = _out_path(args.out)
    except (OSError, ValueError, KeyError, GuardError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3

    from app.services.market_events.session_calendar import is_trading_session

    loaded = asyncio.run(
        load_inputs(spec.DESIGN_START, spec.DESIGN_END, is_trading_session)
    )
    study = run_study(loaded.study)
    artifact = {
        **plan,
        "generated_at": datetime.now(UTC).isoformat(),
        "row_counts": loaded.row_counts,
        "input_sha256": loaded.input_sha256,
        "study": study,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as handle:
        json.dump(artifact, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(
        json.dumps(
            {"row_counts": loaded.row_counts, "input_sha256": loaded.input_sha256},
            indent=2,
        )
    )
    print(f"study_status={study['status']}")
    for leg, result in study["legs"].items():
        arms = result["arms"]
        print(
            f"{leg}: A={arms[spec.ARM_A]['entries']} B={arms[spec.ARM_B]['entries']} "
            f"C={arms[spec.ARM_C]['entries']} filtered={result['sector_filtered']} "
            f"missed_winners={result['sector_removed_missed_winners']} "
            f"wrong_signals_removed={result['sector_removed_wrong_signals']}"
        )
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

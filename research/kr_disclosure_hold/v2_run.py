"""Read-only run of the KR disclosure-HOLD v2 study (daily bars, manifest v4, hk 7355).

    python -m research.kr_disclosure_hold.v2_run --dry-run --window design
    python -m research.kr_disclosure_hold.v2_run --window design --out /abs/path/outside/repo.json
    python -m research.kr_disclosure_hold.v2_run --window test --as-of YYYY-MM-DD \
        --look-ledger /abs/path/outside/repo/look-ledger.jsonl --out /abs/path/outside/repo.json

The design window (any window that is not the registered test look) reports mechanics and
counts only: no returns, no arm metrics, no verdict. The test look needs all of:

* a test look registered for this manifest hash (``test_looks``);
* the pins ``code_files_sha256`` and ``evaluation_contract_sha256`` filled in the manifest and
  equal to the values computed here;
* ``--as-of`` after the exit session of the window's last decision, so every exit has settled
  (the run reads through ``as_of`` minus one day);
* a reservation in ``--look-ledger``, an append-only file outside the repository: one test
  reservation per manifest hash. The reservation is written before any row is read, so a run
  that fails later still uses the look.

``--dry-run`` checks the registration and the pre-registration pin and prints the plan without
reading the database. Exit codes: 0 ok, 3 refused before any read.

Inside the pi api container: ``docker exec <api> python -m research.kr_disclosure_hold.v2_run ...``.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import socket
import sys
from datetime import UTC, date, datetime, timedelta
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
from research.kr_disclosure_hold.v2_data import (
    LOOKBACK_CALENDAR_DAYS,
    load_inputs_v2,
    read_plan,
)
from research.kr_disclosure_hold.v2_engine import run_study

REPO_ROOT = Path(__file__).resolve().parents[2]

# Files whose contents define the study. The manifest pins their combined hash. A commit SHA
# cannot be pinned inside the commit that pins it, so the pin is over file contents.
CODE_FILES = (
    "research/kr_disclosure_hold/spec.py",
    "research/kr_disclosure_hold/events.py",
    "research/kr_disclosure_hold/data.py",
    "research/kr_disclosure_hold/market.py",
    "research/kr_disclosure_hold/arms.py",
    "research/kr_disclosure_hold/run.py",
    "research/kr_disclosure_hold/v2_spec.py",
    "research/kr_disclosure_hold/v2_engine.py",
    "research/kr_disclosure_hold/v2_data.py",
    "research/kr_disclosure_hold/v2_run.py",
    "app/services/market_events/dart_symbol_resolution.py",
    "app/services/market_events/dart_helpers.py",
    "app/core/symbol.py",
    "app/services/market_events/session_calendar.py",
)
# The verdict section of the pre-registration is the evaluation contract.
CONTRACT_BEGIN = "## Verdict (pre-registered; no other rule)"
CONTRACT_END = "## Windows and sealing"
_SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")


def prereg_sha256() -> str:
    return hashlib.sha256((REPO_ROOT / spec.PREREG_V2_RELPATH).read_bytes()).hexdigest()


def code_files_sha256() -> str:
    """sha256 over the study's module files, in ``CODE_FILES`` order, names included."""
    digest = hashlib.sha256()
    for rel in CODE_FILES:
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update((REPO_ROOT / rel).read_bytes() + b"\0")
    return digest.hexdigest()


def evaluation_contract_sha256() -> str:
    """sha256 of the verdict section of the pre-registration."""
    text = (REPO_ROOT / spec.PREREG_V2_RELPATH).read_text(encoding="utf-8")
    begin = text.index(CONTRACT_BEGIN)
    end = text.index(CONTRACT_END)
    return hashlib.sha256(text[begin:end].encode("utf-8")).hexdigest()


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


def fetch_registry_snapshot():
    """Fetch one validated OpenDART registry snapshot for the whole run."""
    from app.services.market_events.dart_helpers import fetch_dart_corp_registry

    return asyncio.run(fetch_dart_corp_registry())


def is_exact_test_window(window: tuple[date, date]) -> bool:
    """Only the registered test window itself is judged and reserves the one look."""
    return window == (
        date.fromisoformat(spec.TEST_WINDOW[0]),
        date.fromisoformat(spec.TEST_WINDOW[1]),
    )


def check_window_scope(window: tuple[date, date]) -> None:
    """Only the registered test window may read the sealed period, lookback included.

    The study reads from ``LOOKBACK_CALENDAR_DAYS`` before the window start to the read end
    (``read_plan``). Any other window whose read interval touches the sealed period is
    refused before any read, dry runs included: a partial slice, a window after the seal
    whose lookback reaches back into it, or a slice that crosses the seal.
    """
    start, _end = window
    read_from = start - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    read_to = read_plan(window)
    touches_seal = _overlaps((read_from, read_to), spec.TEST_WINDOW)
    if touches_seal and not is_exact_test_window(window):
        raise GuardError(
            "a window whose data read (including the lookback) touches the sealed test period "
            "must be exactly the registered test window; this window is refused"
        )


def check_test_window_v2(window: tuple[date, date], digest: str) -> None:
    """A window that overlaps the sealed test period needs a registered look for this manifest."""
    if not _overlaps(window, spec.TEST_WINDOW):
        return
    looks = registry_entry().get("test_looks", [])
    if not looks or looks[-1].get("manifest_sha256") != digest:
        raise GuardError(
            "test window refused: append a test look for this manifest hash to the registry first"
        )


def check_test_pins(manifest: dict[str, Any]) -> None:
    """The test look needs its two code and contract pins filled and equal to this code."""
    hashes = manifest["hashes"]
    for key in ("code_files_sha256", "evaluation_contract_sha256"):
        value = hashes.get(key)
        if not isinstance(value, str) or not _SHA256.match(value):
            raise GuardError(
                f"test window refused: manifest pin {key} is still pending"
            )
    if hashes["code_files_sha256"] != code_files_sha256():
        raise GuardError("test window refused: the code differs from the manifest pin")
    if hashes["evaluation_contract_sha256"] != evaluation_contract_sha256():
        raise GuardError(
            "test window refused: the evaluation contract differs from the manifest pin"
        )
    resolution = manifest["hashes"].get("exposure_resolution")
    if (
        not isinstance(resolution, dict)
        or resolution.get("status") != "resolved"
        or not str(resolution.get("decision_ref") or "").strip()
        or not str(resolution.get("statement") or "").strip()
    ):
        raise GuardError(
            "test window refused: the prior-exposure question for 2026-10-01..2026-11-27 is not "
            "resolved in the manifest (hashes.exposure_resolution needs status resolved, a "
            "decision_ref and a statement)"
        )


# Searched days after the window end for the exit session. The XKRX calendar classifies
# dates in a bounded range; a date it cannot classify is never a session, so the search must
# stop rather than wait for a session that may not exist.
_EXIT_SEARCH_DAYS = 60


def required_as_of(window: tuple[date, date], is_session) -> date:
    """Earliest as-of date at which the window's last decision has fully settled.

    The last decision is the window's last session; its longest exit is the session
    ``max(HORIZONS_SESSIONS)`` sessions later, and that session's daily bar is final from
    the next calendar day. Refused when no exit session is found within the search bound.
    """
    _start, end = window
    day = end
    found: list[date] = []
    for _ in range(_EXIT_SEARCH_DAYS):
        day += timedelta(days=1)
        if is_session(spec.MARKET, day):
            found.append(day)
            if len(found) == max(spec.HORIZONS_SESSIONS):
                return found[-1] + timedelta(days=1)
    raise GuardError(
        f"no exit session found within {_EXIT_SEARCH_DAYS} days of the window end; "
        "the calendar cannot classify the window's exit"
    )


def check_look_ledger(path: Path, manifest: dict[str, Any]) -> None:
    """The ledger is the one path the manifest pins; any other path could reserve a second look."""
    pinned = manifest["hashes"].get("look_ledger")
    if not isinstance(pinned, str) or not pinned.strip():
        raise GuardError(
            "test window refused: manifest pin look_ledger is still pending"
        )
    if Path(pinned).expanduser().resolve() != path.expanduser().resolve():
        raise GuardError(
            "test window refused: --look-ledger is not the manifest-pinned ledger"
        )


def check_ledger_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_absolute():
        raise GuardError("--look-ledger must be an absolute path")
    if REPO_ROOT in resolved.parents or resolved == REPO_ROOT:
        raise GuardError("--look-ledger must be outside the repository")
    return resolved


def _read_ledger(ledger: Path) -> list[dict[str, Any]]:
    """Every reservation line, or a refusal naming the first line that is not valid JSON."""
    if not ledger.exists():
        return []
    entries: list[dict[str, Any]] = []
    for number, line in enumerate(ledger.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            raise GuardError(
                f"look ledger line {number} is not valid JSON; repair the ledger by hand "
                "before any test look"
            ) from None
        if not isinstance(entry, dict):
            raise GuardError(
                f"look ledger line {number} is not an object; repair the ledger by hand"
            )
        entries.append(entry)
    return entries


def reserve_look(ledger: Path, digest: str, as_of: date) -> None:
    """Append one test reservation for this manifest hash, or refuse if one exists.

    The read, the check and the append run under an exclusive ``flock`` on a sidecar lock
    file, so two concurrent test runs cannot both reserve the one look.
    """
    ledger.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ledger.with_name(ledger.name + ".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            for entry in _read_ledger(ledger):
                if (
                    entry.get("manifest_sha256") == digest
                    and entry.get("window") == "test"
                ):
                    raise GuardError(
                        "test look already reserved for this manifest hash: one look per manifest"
                    )
            record = {
                "manifest_sha256": digest,
                "window": "test",
                "as_of": as_of.isoformat(),
                "reserved_at": datetime.now(UTC).isoformat(),
                "host": socket.gethostname(),
            }
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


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


def _summary(document: dict[str, Any]) -> str:
    lines = []
    for leg, horizons in document["study"]["legs"].items():
        for horizon, body in horizons.items():
            head = (
                f"{leg} h={horizon}: covered={body['candidates_covered']} "
                f"not_collected={body['not_collected']} "
                f"purged={body['purged_label_window']} filled={body['filled']} "
                f"skipped={body['skipped_n']}"
            )
            if body.get("judged"):
                primary = body["by_cost"][format(spec.PRIMARY_COST, "f")]["arms"]
                head += (
                    f" verdict={body['verdict']} median_net(40bp) "
                    f"A={primary[spec.ARM_A]['median_net']} "
                    f"B={primary[spec.ARM_B]['median_net']} "
                    f"C={primary[spec.ARM_C]['median_net']}"
                )
            lines.append(head)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--window", choices=("design", "test"), default="design")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--as-of", type=date.fromisoformat, dest="as_of")
    parser.add_argument("--look-ledger", type=Path, dest="look_ledger")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="check the registration and print the plan only",
    )
    args = parser.parse_args(argv)
    from app.services.market_events.session_calendar import is_trading_session

    try:
        digest = check_registration_v2()
        window = resolve_window_v2(args.window, args.start, args.end)
        check_window_scope(window)
        check_test_window_v2(window, digest)
        judged = is_exact_test_window(window)
        plan = {
            "spec_id": spec.SPEC_ID_V2,
            "hypothesis_id": spec.HYPOTHESIS,
            "manifest_sha256": digest,
            "prereg_sha256": prereg_sha256(),
            "window": [window[0].isoformat(), window[1].isoformat()],
            "touches_test_window": _overlaps(window, spec.TEST_WINDOW),
            "judged": judged,
            "as_of": args.as_of.isoformat() if args.as_of else None,
            "read_through": read_plan(window, args.as_of).isoformat(),
            "code_sha": code_sha(),
            "host": socket.gethostname(),
        }
        if args.dry_run:
            print(json.dumps({"dry_run": True, **plan}, ensure_ascii=False, indent=2))
            return 0
        if args.out is None:
            raise GuardError("--out is required for a real run")
        out_path = check_out_path(args.out)
        if judged:
            manifest = _load_json(spec.MANIFEST_RELPATH_V2)
            check_test_pins(manifest)
            if args.look_ledger is not None:
                check_look_ledger(args.look_ledger, manifest)
            if args.as_of is None:
                raise GuardError(
                    "test window refused: --as-of is required for the test look"
                )
            if args.look_ledger is None:
                raise GuardError(
                    "test window refused: --look-ledger is required for the test look"
                )
            needed = required_as_of(window, is_trading_session)
            if args.as_of < needed:
                raise GuardError(
                    f"test window refused: --as-of must be {needed.isoformat()} or later, "
                    "after the last decision's exit has settled"
                )
        corp_registry = fetch_registry_snapshot()
        if judged and not corp_registry:
            raise GuardError(
                "test window refused: OpenDART corp registry is unavailable; no look was reserved"
            )
        if judged:
            reserve_look(check_ledger_path(args.look_ledger), digest, args.as_of)
    except GuardError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3

    loaded = asyncio.run(
        load_inputs_v2(
            window,
            is_trading_session,
            corp_registry=corp_registry,
            judged=judged,
            as_of=args.as_of,
        )
    )
    study = run_study(loaded.study, judged=judged)
    document = {
        **plan,
        "generated_at": datetime.now(UTC).isoformat(),
        "row_counts": loaded.row_counts,
        "input_sha256": loaded.input_sha256,
        "symbol_resolution": loaded.symbol_resolution_counts,
        "receipt_symbol_resolution": loaded.receipt_symbol_resolution,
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

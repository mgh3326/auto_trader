"""Read-only AT database preflight for the hk 7316 study.

The study window remains unopened while the registry has no counted look.
This CLI's preflight reads database catalog metadata only and starts a
read-only transaction; it never reads candidates, returns, or notice payloads.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import text

from research.upbit_notice_hold.engine import (
    Candidate,
    CoverageWindow,
    Notice,
    evaluate,
)

ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = ROOT / "research/experiments/registry.json"
HYPOTHESIS_ID = "HK-7316-upbit-notice-hold"

REQUIRED_TABLES = (
    "research.upbit_shadow_candidates",
    "research.upbit_shadow_virtual_trades",
    "public.market_events",
    "public.market_event_revisions",
    "public.upbit_symbol_universe",
)


async def _preflight() -> dict[str, object]:
    # Import lazily: application settings are process-wide and require secrets;
    # importing the pure research module must not load them.
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            result = await session.execute(
                text(
                    "SELECT name, to_regclass(name) IS NOT NULL AS present "
                    "FROM unnest(CAST(:names AS text[])) AS t(name)"
                ),
                {"names": list(REQUIRED_TABLES)},
            )
            tables = {str(row.name): bool(row.present) for row in result}
    return {
        "study": "HK-7316-upbit-notice-hold",
        "mode": "catalog_preflight_read_only",
        "database_transaction": "READ ONLY",
        "tables": tables,
        "ready_for_registered_read": all(tables.values()),
        "registry_k": _registry_entry()["k"],
        "test_window_opened": False,
        "note": "No candidate, notice, price, or outcome rows were read. Register a test look before any window read.",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="check required table names only in a read-only transaction",
    )
    mode.add_argument(
        "--input-json",
        type=Path,
        help="AT-only prepared snapshot to score after a registered look",
    )
    parser.add_argument(
        "--look", type=int, help="registered test-look sequence for --input-json"
    )
    args = parser.parse_args(argv)
    if args.preflight:
        try:
            payload = asyncio.run(_preflight())
        except (
            Exception
        ) as exc:  # database errors are reported without connection details
            print(
                json.dumps(
                    {
                        "mode": "catalog_preflight_read_only",
                        "error": type(exc).__name__,
                    },
                    sort_keys=True,
                )
            )
            return 1
        print(json.dumps(payload, sort_keys=True))
        return 0 if payload["ready_for_registered_read"] else 2
    if args.look is None or args.look < 1:
        parser.error("--input-json requires a positive --look")
    try:
        payload = _evaluate_registered_input(args.input_json, args.look)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        error = {"mode": "registered_study_read_only", "error": type(exc).__name__}
        if str(exc) == "net_return must be a finite decimal string":
            error["message"] = str(exc)
        print(json.dumps(error, sort_keys=True))
        return 2
    print(json.dumps(payload, sort_keys=True))
    result = payload.get("result")
    return (
        3
        if isinstance(result, dict) and result.get("status") == "insufficient_evidence"
        else 0
    )


def _aware_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamps must include a timezone")
    return parsed


def _registry_entry() -> dict[str, object]:
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    entry = next(
        (item for item in registry["hypotheses"] if item["id"] == HYPOTHESIS_ID),
        None,
    )
    if entry is None:
        raise ValueError("study is not registered")
    return entry


def _evaluate_registered_input(path: Path, look: int) -> dict[str, object]:
    """Validate registration before opening the supplied study-window file."""
    entry = _registry_entry()
    if entry["k"] < look:
        raise ValueError("test look is not registered")
    look_record = next(
        (item for item in entry["test_looks"] if item["seq"] == look), None
    )
    if look_record is None:
        raise ValueError("test look is not registered")
    manifest_path = ROOT / entry["manifest"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest_hash = hashlib.sha256(canonical).hexdigest()
    if (
        manifest_hash != entry["manifest_sha256"]
        or look_record["manifest_sha256"] != manifest_hash
    ):
        raise ValueError("registered manifest hash mismatch")
    if manifest["status"] != "sealed":
        raise ValueError("manifest is not sealed")
    report_path = ROOT / look_record["report"]
    report_hash = hashlib.sha256(report_path.read_bytes()).hexdigest()
    if report_hash != look_record["report_sha256"]:
        raise ValueError("registered report hash mismatch")

    # Bind the exact snapshot bytes before parsing any candidate membership.
    snapshot_hash = manifest["hashes"]["dataset_manifest"]["snapshot_sha256"]
    snapshot_bytes = path.read_bytes()
    if hashlib.sha256(snapshot_bytes).hexdigest() != snapshot_hash:
        raise ValueError("registered snapshot hash mismatch")
    payload = json.loads(snapshot_bytes)
    test_period = manifest["splits"]["test"]["period"]
    if payload["look"] != look or payload["window"] != test_period:
        raise ValueError("input window does not match registered test look")
    period_start = _aware_datetime(test_period["start"])
    period_end = _aware_datetime(test_period["end"])
    if period_start >= period_end:
        raise ValueError("registered test period must have start before end")

    candidate_rows = payload["candidates"]
    candidate_decisions = [
        _aware_datetime(row["decision_at"]) for row in candidate_rows
    ]
    if any(
        not period_start <= decision < period_end for decision in candidate_decisions
    ):
        raise ValueError("candidate decision_at is outside registered test period")

    candidates = [
        Candidate(
            candidate_id=str(row["candidate_id"]),
            symbol=str(row["symbol"]),
            decision_at=decision_at,
            family=str(row["family"]),
            config_id=str(row["config_id"]),
            net_return=_decimal(row["net_return"])
            if row.get("net_return") is not None
            else None,
            horizon_bars=int(row["horizon_bars"]),
            disposition=str(row.get("disposition", "signal")),
            matched_price_control=_bool_value(row, "matched_price_control"),
            market_event_state=row.get("market_event_state"),
            market_event_observed_at=(
                _aware_datetime(row["market_event_observed_at"])
                if row.get("market_event_observed_at") is not None
                else None
            ),
            preseen_spike=_bool_value(row, "preseen_spike", default=False),
        )
        for row, decision_at in zip(candidate_rows, candidate_decisions, strict=True)
    ]
    notices = [
        Notice(
            symbol=str(row["symbol"]),
            kind=str(row["kind"]),
            provider_at=_aware_datetime(row["provider_at"]),
            first_received_at=_aware_datetime(row["first_received_at"]),
            source=str(row["source"]),
            source_event_id=str(row["source_event_id"]),
            revision_observed_at=(
                _aware_datetime(row["revision_observed_at"])
                if row.get("revision_observed_at") is not None
                else None
            ),
        )
        for row in payload["notices"]
    ]
    coverage = [
        CoverageWindow(
            start_at=_aware_datetime(row["start_at"]),
            end_at=_aware_datetime(row["end_at"]),
        )
        for row in payload["coverage_windows"]
    ]
    result = evaluate(
        candidates,
        notices,
        collector_start_at=_aware_datetime(payload["collector_start_at"]),
        coverage_windows=coverage,
    )
    return {
        "study": HYPOTHESIS_ID,
        "mode": "registered_study_read_only",
        "look": look,
        "manifest_sha256": manifest_hash,
        "window": test_period,
        "result": result,
    }


def _bool_value(
    row: dict[str, object], key: str, *, default: bool | None = None
) -> bool | None:
    value = row.get(key, default)
    if value is not None and type(value) is not bool:
        raise ValueError(f"{key} must be a JSON boolean")
    return value


def _decimal(value: object) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("net_return must be a decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("net_return must be a finite decimal string") from exc
    if not parsed.is_finite():
        raise ValueError("net_return must be a finite decimal string")
    return parsed


if __name__ == "__main__":
    raise SystemExit(main())

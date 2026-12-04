"""Validate published data-plane manifests and register their partitions."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .store import decode_rows, partition_path, sha256_hex


@dataclass(frozen=True)
class RegistryPartition:
    market: str
    dataset: str
    partition_date: date
    version: str
    manifest_sha256: str
    row_count: int
    coverage_ratio: float | None
    gap_reason: str | None
    file_path: str
    file_sha256: str
    file_bytes: int
    served_by: str | None
    available_at: datetime

    def as_insert_params(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "dataset": self.dataset,
            "partition_date": self.partition_date,
            "version": self.version,
            "manifest_sha256": self.manifest_sha256,
            "row_count": self.row_count,
            "coverage_ratio": self.coverage_ratio,
            "gap_reason": self.gap_reason,
            "file_path": self.file_path,
            "file_sha256": self.file_sha256,
            "file_bytes": self.file_bytes,
            "served_by": self.served_by,
            "available_at": self.available_at,
        }


@dataclass(frozen=True)
class RegistryFailure:
    manifest: str
    partition: str
    reason: str


@dataclass
class RegisterReport:
    valid: list[RegistryPartition] = field(default_factory=list)
    failures: list[RegistryFailure] = field(default_factory=list)
    inserted: int = 0


def _aware_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("partition has no available_at timestamp")
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("available_at timestamp has no UTC offset")
    return timestamp


def _read_partition(root: Path, manifest: Path, raw_line: bytes) -> RegistryPartition:
    entry = json.loads(raw_line)
    if not isinstance(entry, dict):
        raise ValueError("manifest entry is not an object")
    market = entry.get("market")
    dataset = entry.get("dataset")
    if not isinstance(market, str) or not market:
        raise ValueError("manifest market is missing")
    if not isinstance(dataset, str) or not dataset:
        raise ValueError("manifest dataset is missing")
    partition_day = date.fromisoformat(entry["partition_date"])
    expected_manifest = root / dataset / market / "manifest.jsonl"
    if manifest.resolve() != expected_manifest.resolve():
        raise ValueError("manifest path does not match its market and dataset")

    expected_file = partition_path(root, dataset, market, partition_day)
    relative_path = expected_file.relative_to(root).as_posix()
    if entry.get("path") != relative_path:
        raise ValueError("manifest partition path does not match the data-plane layout")
    resolved_root = root.resolve()
    resolved_file = expected_file.resolve(strict=True)
    if not resolved_file.is_relative_to(resolved_root) or not resolved_file.is_file():
        raise ValueError("partition file is outside the root or is not a regular file")

    raw_file = resolved_file.read_bytes()
    file_sha = sha256_hex(raw_file)
    if entry.get("sha256") != file_sha:
        raise ValueError("partition sha256 differs from manifest")
    rows = decode_rows(raw_file)
    row_count = entry.get("rows")
    if type(row_count) is not int or row_count < 0 or row_count != len(rows):
        raise ValueError("partition row count differs from manifest")
    available = [_aware_timestamp(row.get("available_at")) for row in rows]
    if not available:
        raise ValueError("partition has no rows from which to derive available_at")

    coverage = entry.get("coverage")
    if coverage is not None:
        if isinstance(coverage, bool) or not isinstance(coverage, (int, float)):
            raise ValueError("coverage is not numeric")
        coverage = float(coverage)
        if not math.isfinite(coverage) or not 0 <= coverage <= 1:
            raise ValueError("coverage is outside [0, 1]")
    served_by = entry.get("served_by")
    if served_by is not None and not isinstance(served_by, str):
        raise ValueError("served_by is not text")
    gap_reason = entry.get("gap_reason", entry.get("missing_reason"))
    missing = entry.get("missing", [])
    if gap_reason is None and isinstance(missing, list):
        reasons = sorted(
            {
                item["reason"]
                for item in missing
                if isinstance(item, dict) and isinstance(item.get("reason"), str)
            }
        )
        gap_reason = ";".join(reasons) or None
    if gap_reason is not None and not isinstance(gap_reason, str):
        raise ValueError("gap reason is not text")
    version = entry.get("contract")
    if not isinstance(version, str) or not version:
        raise ValueError("manifest contract version is missing")

    return RegistryPartition(
        market=market,
        dataset=dataset,
        partition_date=partition_day,
        version=version,
        manifest_sha256=hashlib.sha256(raw_line.rstrip(b"\r\n")).hexdigest(),
        row_count=row_count,
        coverage_ratio=coverage,
        gap_reason=gap_reason,
        file_path=str(resolved_file),
        file_sha256=file_sha,
        file_bytes=len(raw_file),
        served_by=served_by,
        available_at=max(available),
    )


def read_partitions(root: Path) -> RegisterReport:
    """Read every published partition manifest below ``root`` and verify files."""
    report = RegisterReport()
    root = root.resolve()
    for manifest in sorted(root.rglob("manifest.jsonl")):
        try:
            content = manifest.read_bytes()
        except OSError as exc:
            report.failures.append(
                RegistryFailure(
                    str(manifest),
                    "unknown",
                    f"manifest unreadable: {type(exc).__name__}",
                )
            )
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            if not line.strip():
                continue
            partition = f"{manifest}:{number}"
            try:
                report.valid.append(_read_partition(root, manifest, line))
            except (KeyError, OSError, TypeError, ValueError, EOFError) as exc:
                report.failures.append(
                    RegistryFailure(str(manifest), partition, str(exc))
                )
    return report


def register_root(
    root: Path,
    *,
    commit: bool = False,
    insert: Callable[[list[dict[str, Any]]], int] | None = None,
) -> RegisterReport:
    """Validate a root and optionally insert valid rows through ``insert``."""
    report = read_partitions(root)
    if commit:
        if insert is None:
            raise ValueError("commit requires a registry insert function")
        report.inserted = insert(
            [partition.as_insert_params() for partition in report.valid]
        )
    return report


async def insert_partitions(rows: list[Mapping[str, Any]], database_url: str) -> int:
    """Insert rows idempotently using ON CONFLICT DO NOTHING."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    if not rows:
        return 0
    engine = create_async_engine(database_url)
    statement = text("""
        INSERT INTO research.data_plane_partitions (
            market, dataset, partition_date, version, manifest_sha256,
            row_count, coverage_ratio, gap_reason, file_path, file_sha256,
            file_bytes, served_by, available_at
        ) VALUES (
            :market, :dataset, :partition_date, :version, :manifest_sha256,
            :row_count, :coverage_ratio, :gap_reason, :file_path, :file_sha256,
            :file_bytes, :served_by, :available_at
        ) ON CONFLICT DO NOTHING
    """)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(statement, list(rows))
            return result.rowcount or 0
    finally:
        await engine.dispose()

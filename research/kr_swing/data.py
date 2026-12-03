"""Hash-pinned, holdout-guarded read of the KR causal export.

The export is the kr-corpus-v1 main-scope panel with PIT membership and
explicit terminal events (``research/kr_delist_repair``). Every read passes the
kr-corpus holdout guard (``research/kr_corpus/backtest/holdout_guard.py``): a
range that touches the sealed holdout (2025-01-01..2026-07-31) raises, it is
never filtered. Reading past the exploration end additionally needs the
explicit diagnostic flag; the CLI sets it only with ``--confirm-diagnostic-look``.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq

from research.kr_boosting.panel import (
    MANIFEST_NAME,
    PARQUET_NAME,
    ExportIdentity,
    Panel,
    build_panel,
    verify_export,
)
from research.kr_corpus.backtest.holdout_guard import (
    HoldoutAccessError,
    assert_path_not_holdout,
    assert_range_not_holdout,
)
from research.kr_swing.config import EXPLORATION_END, EXPLORATION_START

__all__ = [
    "DiagnosticNotConfirmed",
    "ExportMismatch",
    "HoldoutAccessError",
    "load_panel",
]

_COLUMNS = (
    "symbol",
    "listing_id",
    "market",
    "session",
    "session_state",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "available_at",
    "is_terminal_session",
    "terminal_outcome",
    "payout_semantics",
    "terminal_available_at",
)


class DiagnosticNotConfirmed(PermissionError):
    """A read past the exploration end was requested without the diagnostic flag."""


class ExportMismatch(ValueError):
    """The export's hashes differ from the registered manifest's pins."""


def check_pins(identity: ExportIdentity, pins: dict[str, str]) -> None:
    want_parquet = pins.get("dataset_parquet_sha256_kr")
    want_manifest = pins.get("dataset_manifest_sha256_kr")
    if identity.parquet_sha256 != want_parquet:
        raise ExportMismatch(
            f"parquet sha256 {identity.parquet_sha256} != registered {want_parquet}"
        )
    if identity.manifest_sha256 != want_manifest:
        raise ExportMismatch(
            f"export manifest sha256 {identity.manifest_sha256} "
            f"!= registered {want_manifest}"
        )


def load_panel(
    export_dir: Path,
    *,
    last_session: date,
    allow_diagnostic: bool = False,
    pins: dict[str, str] | None = None,
) -> tuple[Panel, ExportIdentity]:
    """Load sessions ``<= last_session`` as a dense panel.

    The holdout date and path guards run before any file is opened, so a refusal never
    depends on the data. ``pins`` (registered hashes) are checked when given.
    """
    assert_range_not_holdout(EXPLORATION_START, last_session)
    if last_session > EXPLORATION_END and not allow_diagnostic:
        raise DiagnosticNotConfirmed(
            f"reading through {last_session} needs the diagnostic flag"
        )
    # Path gate before any file is opened: the directory and both files are
    # resolved (symlinks followed) and must not sit under the sealed holdout.
    export_dir = assert_path_not_holdout(export_dir)
    for name in (MANIFEST_NAME, PARQUET_NAME):
        assert_path_not_holdout(export_dir / name)
    identity = verify_export(export_dir)
    if pins is not None:
        check_pins(identity, pins)
    table = pq.read_table(
        export_dir / PARQUET_NAME,
        columns=list(_COLUMNS),
        filters=[("session", "<=", last_session)],
    )
    rows = table.to_pandas()
    if len(rows) and rows["session"].max() > last_session:
        raise AssertionError("parquet filter returned a session past last_session")
    return build_panel(rows), identity


def read_manifest_pins(path: Path) -> dict[str, str]:
    """The registered manifest's dataset pins."""
    hashes = json.loads(path.read_text())["hashes"]
    return {
        key: hashes[key]
        for key in ("dataset_parquet_sha256_kr", "dataset_manifest_sha256_kr")
    }


def export_files(export_dir: Path) -> tuple[Path, Path]:
    return export_dir / PARQUET_NAME, export_dir / MANIFEST_NAME

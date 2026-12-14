"""hk 8716: application code names the moved tables only through ``public``.

The ``research.<name>`` views exist for Fillwire and Factortrail and for the old
application image. Nothing under ``app/`` or ``scripts/`` may use them; the only
place that defines them is the 8716 migration.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "alembic" / "versions" / "20261213_hk8716_research_public.py"


def _moved_names() -> list[str]:
    source = MIGRATION.read_text(encoding="utf-8")
    return re.findall(r'\(\s*"(\w+)",\s*"(?:writer|reader|app)"\s*\)', source)


MOVED = _moved_names()
PATTERN = re.compile(r"research\.(" + "|".join(MOVED) + r")\b")
SCANNED = ("app", "scripts", "research", "config", "deploy")
SUFFIXES = {".py", ".yaml", ".yml", ".sql", ".toml"}
# Sealed, hash-pinned research records keep the name they were registered with.
SEALED = {
    "research/kr_futures_sessions/PREREG.md",
    "research/experiments/manifests/hk-7315-futures-day-night.json",
}
# The snapshot of the Fillwire-facing contract keeps the old names until it is
# regenerated together with Fillwire (a separate change).
SNAPSHOT_KEY = {"scripts/export_market_data_schema.py"}


def test_the_moved_set_was_read_from_the_migration() -> None:
    assert len(MOVED) == 22


def test_no_application_module_names_a_moved_research_table() -> None:
    offenders: list[str] = []
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*")):
            if path.suffix not in SUFFIXES or not path.is_file():
                continue
            relative = path.relative_to(ROOT).as_posix()
            if relative in SNAPSHOT_KEY or relative in SEALED:
                continue
            for number, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                # The collection registry documents Fillwire's old output names.
                if relative == "config/collection_registry.yaml" and "outputs:" in line:
                    continue
                if PATTERN.search(line):
                    offenders.append(f"{relative}:{number}: {line.strip()[:100]}")
    assert offenders == []


@pytest.mark.parametrize("name", ["research.coin_signal_runs"])
def test_tables_that_did_not_move_keep_their_schema(name: str) -> None:
    # hk 8773's coin tables are outside this move; the guard must not catch them.
    assert not PATTERN.search(name)

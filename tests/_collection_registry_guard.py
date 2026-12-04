"""Distinguish the collection inventory from a Prefect deployment manifest."""

from pathlib import Path

import yaml


def is_collection_inventory(path: Path, project_root: Path) -> bool:
    if path != project_root / "config" / "collection_registry.yaml":
        return False
    registry = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(registry, dict) and registry.keys() == {"collectors"}
    assert isinstance(registry["collectors"], list)
    return True

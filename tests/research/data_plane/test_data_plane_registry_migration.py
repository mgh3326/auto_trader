from __future__ import annotations

import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261204_hk8385_data_plane_partitions.py"
)


@pytest.mark.unit
def test_data_plane_registry_migration_is_insert_only_and_refuses_data_loss():
    source = MIGRATION.read_text()
    revision = re.search(r'^revision:.*?= "([^"]+)"', source, re.MULTILINE)
    assert revision is not None
    assert len(revision.group(1)) <= 32
    assert re.search(
        r'sa\.Column\(\s*"available_at",\s*sa\.DateTime\(timezone=True\),\s*nullable=True',
        source,
        re.DOTALL,
    )
    script = ScriptDirectory.from_config(
        Config(str(MIGRATION.parents[2] / "alembic.ini"))
    )
    head = script.get_current_head()
    assert head is not None
    assert revision.group(1) in {item.revision for item in script.walk_revisions()}
    assert script.get_revision(revision.group(1)).down_revision == (
        "20261204_hk8274_final_fill"
    )

    assert '"data_plane_partitions"' in source
    for column in (
        "market",
        "dataset",
        "partition_date",
        "version",
        "manifest_sha256",
        "row_count",
        "coverage_ratio",
        "gap_reason",
        "file_path",
        "file_sha256",
        "file_bytes",
        "served_by",
        "available_at",
        "first_registered_at",
    ):
        assert f'"{column}"' in source

    assert "BEFORE UPDATE OR DELETE ON {TABLE}" in source
    assert "BEFORE TRUNCATE ON {TABLE}" in source
    assert "GRANT SELECT, INSERT ON {TABLE} TO at_app" in source
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in source
    assert (
        "refusing to downgrade: research.data_plane_partitions contains records"
        in source
    )

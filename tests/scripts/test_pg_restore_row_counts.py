from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SQL_FILE = Path(__file__).resolve().parents[2] / "scripts/sql/pg_restore_row_counts.sql"


def test_read_only_setting_precedes_first_query_and_query_ends_with_gexec() -> None:
    sql = re.sub(r"(?m)^\s*--.*(?:\n|$)", "", SQL_FILE.read_text()).lstrip()
    setting = re.match(
        r"SET\s+default_transaction_read_only\s*=\s*on\s*;", sql, re.IGNORECASE
    )
    assert setting is not None
    generator = sql[setting.end() :].lstrip()
    assert generator.startswith("SELECT format(")
    assert re.search(
        r"ORDER BY schemaname, tablename\s*\\gexec\s*$", generator, re.IGNORECASE
    )

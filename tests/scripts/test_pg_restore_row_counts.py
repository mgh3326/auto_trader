from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SQL_FILE = Path(__file__).resolve().parents[2] / "scripts/sql/pg_restore_row_counts.sql"


def test_read_only_setting_precedes_first_query_and_query_ends_with_gexec() -> None:
    sql = SQL_FILE.read_text()
    setting = "SET default_transaction_read_only = on;"
    assert sql.index(setting) < sql.index("SELECT format(")
    assert sql.rstrip().endswith("\\gexec")

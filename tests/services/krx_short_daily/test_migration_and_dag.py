"""Migration shape and unregistered Dagu copy for the KRX short-selling table (hk 7302)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic" / "versions" / "20261129_hk7302_krx_short_daily.py"
DAG_DIR = REPO / "deploy" / "dagu" / "at-krx-short-daily"


def test_migration_chains_from_the_current_head_and_grants_insert_and_select_only() -> (
    None
):
    text = MIGRATION.read_text(encoding="utf-8")
    assert 'revision: str = "20261129_hk7302_krx_short"' in text
    assert (
        'down_revision: str | Sequence[str] | None = "20261129_hk7288_short_credit"'
        in text
    )
    assert "GRANT SELECT, INSERT ON" in text
    assert "GRANT UPDATE" not in text
    assert "GRANT DELETE" not in text
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "BEFORE UPDATE OR DELETE" in text
    assert "BEFORE TRUNCATE" in text
    assert "refusing to downgrade" in text


def test_dag_copy_runs_weekday_sessions_and_is_not_registered() -> None:
    path = DAG_DIR / "at-krx-short-daily.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul 30 8 * * 2-6"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    script = doc["steps"][0]["script"]
    assert "scripts.collect_krx_short_daily --from-date" in script
    assert "--to-date" in script
    assert "date -d '7 days ago' +%F" in script
    assert "date -d yesterday +%F" in script
    assert "--commit" in script
    header = path.read_text(encoding="utf-8").splitlines()[0]
    assert "Dagu 복사본" in header
    assert "저장소가 등록하지 않는다" in header
    assert {item.name for item in DAG_DIR.glob("*.yaml")} == {path.name}


def test_the_ci_schema_bootstrap_loads_the_insert_only_guard() -> None:
    """CI builds the table from the models; only this loader adds the triggers."""
    from tests._schema_bootstrap import _DDL_STATEMENTS

    guard = [
        statement for statement in _DDL_STATEMENTS if "krx_short_daily" in statement
    ]
    assert any("trg_krx_short_daily_insert_only" in s for s in guard)
    assert any("trg_krx_short_daily_no_truncate" in s for s in guard)

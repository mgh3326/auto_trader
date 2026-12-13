from __future__ import annotations

from pathlib import Path


def test_new_retention_migration_contains_upgrade_and_downgrade_policy_sql() -> None:
    versions_dir = Path("alembic/versions")
    matches = sorted(versions_dir.glob("*_add_kr_candles_retention_policy.py"))
    assert matches, "retention migration file is missing"

    content = matches[-1].read_text(encoding="utf-8")

    assert "add_retention_policy" in content
    assert "remove_retention_policy" in content
    assert "kr_candles_1m" in content
    assert "kr_candles_5m" in content
    assert "kr_candles_15m" in content
    assert "kr_candles_30m" in content
    assert "kr_candles_1h" in content
    assert "90 days" in content


def test_sql_script_contains_90_day_retention_policy_for_both_tables() -> None:
    content = Path("scripts/sql/kr_candles_timescale.sql").read_text(encoding="utf-8")

    assert "add_retention_policy" in content
    assert "remove_retention_policy" in content
    assert "v_relation_prefix CONSTANT TEXT := 'public.kr_candles_'" in content
    assert "'1m'" in content
    assert "'5m'" in content
    assert "'15m'" in content
    assert "'30m'" in content
    assert "'1h'" in content
    assert "timescaledb.materialized_only = false" in content
    assert "INTERVAL '5 minutes'" in content or "INTERVAL ''5 minutes''" in content
    assert "90 days" in content

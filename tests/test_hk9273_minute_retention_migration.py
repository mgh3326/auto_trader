"""hk 9273: remove 365-day retention from public 1m candles, keep compression.

Offline shape only: rendered SQL, the three tables, compression and the
continuous aggregates untouched, downgrade restoring 365 days. The TimescaleDB
round trip is CI's.
"""

import importlib.util
import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261217_hk9273_noretention"
PREVIOUS = "20261215_hk9124_liquidity_codes"
VERSIONS = ROOT / "alembic" / "versions"
MINUTES = {
    "public.kr_candles_1m",
    "public.us_candles_1m",
    "public.crypto_candles_1m",
}
REMOVE = re.compile(
    r"PERFORM remove_retention_policy\('([^']+)'(?:, if_exists => TRUE)?\)"
)
ADD = re.compile(r"PERFORM add_retention_policy\('([^']+)', INTERVAL '([^']+)'\)")


def _module():
    path = VERSIONS / "20261217_hk9273_minute_retention.py"
    spec = importlib.util.spec_from_file_location("hk9273_noretention", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _downgrade_sql(module) -> str:
    original = module.upgrade
    module.upgrade = module.downgrade
    try:
        return offline_sql(module)
    finally:
        module.upgrade = original


def test_revision_chains_after_the_previous_and_stays_one_line() -> None:
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION)
    assert migration.revision == REVISION
    assert migration.down_revision == PREVIOUS

    directory = ScriptDirectory(str(ROOT / "alembic"))
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}
    assert len(REVISION) <= 32


def test_upgrade_removes_retention_for_exactly_the_three_one_minute_tables() -> None:
    upgrade = offline_sql(_module())

    removed = REMOVE.findall(upgrade)
    assert sorted(removed) == sorted(MINUTES)
    assert len(removed) == 3
    assert all(
        f"PERFORM remove_retention_policy('{table}', if_exists => TRUE)" in upgrade
        for table in MINUTES
    )


def test_upgrade_touches_no_compression_and_no_aggregate_retention() -> None:
    upgrade = offline_sql(_module())

    assert "add_retention_policy" not in upgrade
    assert "add_compression_policy" not in upgrade
    assert "remove_compression_policy" not in upgrade
    assert "compress" not in upgrade.lower()
    for width in ("5m", "15m", "30m", "1h"):
        assert width not in upgrade


def test_upgrade_keeps_the_plain_postgresql_guard_and_timescaledb_requirement() -> None:
    upgrade = offline_sql(_module())

    assert (
        "IF NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'timescaledb')"
        in upgrade
    )
    assert "current_user = 'at_migration_owner'" in upgrade
    assert (
        "RAISE EXCEPTION 'timescaledb is required for operational minute storage'"
        in upgrade
    )


def test_downgrade_restores_365_day_retention_on_those_three_tables_only() -> None:
    downgrade = _downgrade_sql(_module())

    added = ADD.findall(downgrade)
    assert sorted(added) == sorted((table, "365 days") for table in MINUTES)
    assert len(added) == 3
    assert "add_compression_policy" not in downgrade
    assert "remove_compression_policy" not in downgrade
    for width in ("5m", "15m", "30m", "1h"):
        assert width not in downgrade


def test_downgrade_refuses_to_restore_when_chunks_older_than_365_days_exist() -> None:
    downgrade = _downgrade_sql(_module())

    assert "timescaledb_information.chunks" in downgrade
    assert "range_end < now() - INTERVAL '365 days'" in downgrade
    assert (
        "RAISE EXCEPTION 'hk 9273: refusing to restore 365-day retention" in downgrade
    )
    for name in ("kr_candles_1m", "us_candles_1m", "crypto_candles_1m"):
        assert f"'{name}'" in downgrade
    assert downgrade.index("RAISE EXCEPTION 'hk 9273") < downgrade.index(
        "PERFORM add_retention_policy"
    )


def test_contract_marker_allows_the_migration_shape() -> None:
    path = VERSIONS / "20261217_hk9273_minute_retention.py"
    source = path.read_text(encoding="utf-8")
    assert "\n# expand-contract: contract-step 9273\n" in source
    assert source.index("# expand-contract: contract-step 9273") < source.index(
        "from alembic import op"
    )


def test_contract_bullet_states_no_deletion_and_aggregate_retention() -> None:
    contract = (
        ROOT / "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")
    bullet = next(
        line
        for line in contract.splitlines()
        if line.startswith("- hk 8937은 public KR·US·crypto 1분봉")
    )
    assert "hk 9273" in bullet
    assert "dr-8714-1" in bullet
    assert "365일 보관 정책을 제거" in bullet
    assert "삭제되지 않는다" in bullet
    assert "5m·15m·30m·1h 집계의 보관 기간은 365일 그대로" in bullet

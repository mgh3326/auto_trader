"""hk 7360: event mapping, SELECT-only reads, and the import and write boundary."""

from __future__ import annotations

import ast
import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.services.us_premarket_forward import reader

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app" / "services" / "us_premarket_forward"
SCRIPT = ROOT / "scripts" / "us_premarket_forward.py"
MIGRATION = ROOT / "alembic" / "versions" / "20261129_hk7360_us_pfwd.py"

FORBIDDEN_PREFIXES = (
    "app.services.brokers",
    "app.services.order_proposals",
    "app.services.execution_intent_gateway",
    "app.services.execution_ledger",
    "app.services.kis_",
    "app.services.kiwoom_",
    "app.services.toss",
    "app.services.upbit",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.nhplug",
    "app.services.binance",
    "app.services.mock_strategy",
    "app.services.screener_pick_log",
    "app.routers",
    "app.mcp_server",
    "app.tasks",
    "app.jobs",
    "app.models.review",
    "app.services.daily_loss_monitor",
    "app.services.protected_position",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


@pytest.mark.parametrize(
    "path",
    sorted(PACKAGE.glob("*.py")) + [SCRIPT],
    ids=lambda p: p.name,
)
def test_module_imports_no_broker_order_ledger_or_surface(path: Path) -> None:
    for name in _imports(path):
        for prefix in FORBIDDEN_PREFIXES:
            assert not name.startswith(prefix), f"{path.name} imports {name}"


def test_reader_only_selects() -> None:
    source = (PACKAGE / "reader.py").read_text()
    sql = re.findall(r'text\(\s*"""(.*?)"""\s*\)', source, flags=re.S)
    assert sql, "reader must define its SQL with text()"
    for statement in sql:
        head = statement.strip().split()[0].upper()
        assert head == "SELECT", statement
        for verb in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "ALTER", "DROP"):
            assert not re.search(rf"\b{verb}\b", statement), statement


def test_writer_inserts_only_the_two_research_tables() -> None:
    source = (PACKAGE / "writer.py").read_text()
    targets = re.findall(r"INSERT INTO (\S+)", source)
    assert set(targets) == {
        "research.us_premarket_forward_signals",
        "research.us_premarket_forward_labels",
    }
    assert "ON CONFLICT" in source
    for statement in re.findall(r'text\(\s*"""(.*?)"""\s*\)', source, flags=re.S):
        assert not re.search(r"\b(UPDATE|DELETE|TRUNCATE)\b", statement), statement
    # The writer never commits: the caller owns the transaction.
    assert "commit(" not in source


def test_script_default_is_dry_run() -> None:
    from scripts import us_premarket_forward as cli

    record = cli._parse_args(["record", "--date", "2026-11-30", "--slot", "pre"])
    label = cli._parse_args(["label", "--date", "2026-11-30"])
    assert record.commit is False and label.commit is False
    committed = cli._parse_args(
        ["record", "--date", "2026-11-30", "--slot", "post", "--commit"]
    )
    assert committed.commit is True


def test_script_rejects_an_unknown_slot() -> None:
    from scripts import us_premarket_forward as cli

    with pytest.raises(SystemExit):
        cli._parse_args(["record", "--date", "2026-11-30", "--slot", "noon"])


def test_script_exit_codes() -> None:
    from scripts import us_premarket_forward as cli

    assert cli._exit_code({"status": "planned"}) == 0
    assert cli._exit_code({"status": "skipped"}) == 0
    assert cli._exit_code({"status": "refused"}) == 2


def test_benzinga_earnings_maps_its_clock_to_a_release_instant() -> None:
    row = (
        "benzinga",
        "bz-1",
        "AAPL",
        date(2026, 11, 30),
        None,
        None,
        datetime(2026, 11, 30, 12, 5, tzinfo=UTC),
        {"time": "16:00:00"},
    )
    fact = reader._event_fact(row)
    assert fact is not None
    assert fact.provider == "benzinga_earnings"
    # 16:00 ET on 2026-11-30 (EST) is 21:00 UTC
    assert fact.known_at == datetime(2026, 11, 30, 21, 0, tzinfo=UTC)


def test_benzinga_intraday_code_stays_unknown() -> None:
    row = (
        "benzinga",
        "bz-2",
        "AAPL",
        date(2026, 11, 30),
        None,
        None,
        datetime(2026, 11, 30, 12, 5, tzinfo=UTC),
        {"time": "dmh"},
    )
    fact = reader._event_fact(row)
    assert fact is not None and fact.known_at is None


def test_sec_only_item_2_02_counts_and_needs_second_precision() -> None:
    accepted = datetime(2026, 11, 30, 21, 1, 5, tzinfo=UTC)
    second = (
        "sec",
        "0000320193-26-000100",
        "AAPL",
        date(2026, 11, 30),
        accepted,
        "second",
        datetime(2026, 11, 30, 21, 2, tzinfo=UTC),
        {"form": "8-K", "items": "2.02,9.01"},
    )
    fact = reader._event_fact(second)
    assert fact is not None
    assert fact.provider == "sec_8k_2_02"
    assert fact.known_at == accepted

    date_only = second[:5] + ("date",) + second[6:]
    fact_date = reader._event_fact(date_only)
    assert fact_date is not None and fact_date.known_at is None

    other_item = (
        "sec",
        "x",
        "AAPL",
        date(2026, 11, 30),
        accepted,
        "second",
        accepted,
        {"form": "8-K", "items": "5.02"},
    )
    assert reader._event_fact(other_item) is None
    near_miss = other_item[:7] + ({"form": "8-K", "items": "12.02"},)
    assert reader._event_fact(near_miss) is None


def test_pool_symbols_keeps_sources_per_symbol() -> None:
    momentum = [
        reader.MomentumRow(
            symbol="AAPL",
            snapshot_at=datetime(2026, 11, 30, 12, 55, tzinfo=UTC),
            rank=1,
            change_rate=None,
            source="alpaca_screener",
        )
    ]
    screener = [
        reader.ScreenerRow(
            symbol="AAPL",
            change_rate=None,
            computed_at=datetime(2026, 11, 29, 21, 0, tzinfo=UTC),
        )
    ]
    assert reader.pool_symbols(momentum, screener) == {
        "AAPL": ["alpaca_screener", "screener_snapshot"]
    }

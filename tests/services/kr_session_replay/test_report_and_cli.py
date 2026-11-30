"""hk 7589: report assembly, CLI contract and the read-only boundary."""

from __future__ import annotations

import ast
import json
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from app.services.kr_session_replay.model import QuoteTape
from app.services.kr_session_replay.report import build_report
from app.services.kr_session_replay.segments import KST, at_kst
from scripts import kr_session_replay as cli
from tests.services.kr_session_replay.fixtures import (
    DAY,
    DECISION,
    OFFICIAL_000660,
    daily_history,
    minutes_000660,
)

pytestmark = pytest.mark.unit

PACKAGE = Path(__file__).resolve().parents[3] / "app" / "services" / "kr_session_replay"
NONE_TAPE = QuoteTape(status="none", reason="book_tape_not_read")


def _report(**overrides):
    kwargs = {
        "day": DAY,
        "decision_at": DECISION,
        "generated_at": at_kst(DAY, time(21, 0)),
        "trading_day": True,
        "symbols": ("000660", "005930", "000270"),
        "minutes": {"000660": minutes_000660()},
        "daily": {"000660": daily_history()},
        "official": {"000660": OFFICIAL_000660},
        "eligibility": {"000660": True, "005930": True, "000270": None},
        "tapes": {"000660": NONE_TAPE},
    }
    kwargs.update(overrides)
    return build_report(**kwargs)


def test_report_per_symbol_readiness_signal_order_and_undeterminable_fill() -> None:
    report = _report()
    json.dumps(report)  # serialisable as written to the report file
    assert report["schema"] == "kr-session-replay/v2"
    assert report["session_closed"] is True
    by_symbol = {row["symbol"]: row for row in report["symbols"]}

    hynix = by_symbol["000660"]
    readiness = hynix["data_readiness"]
    assert readiness["today_bar"] == "rebuilt_from_minutes"
    assert readiness["close_basis"] == "auction_bar_provisional"
    assert readiness["nxt_quote_tape"]["status"] == "none"
    from_decision = hynix["session"]["nxt_after_from_decision"]
    assert from_decision["first_bar_start"] == "2026-11-30T16:31:00+09:00"
    assert from_decision["open"] == "1238000"
    result = hynix["plan"]
    assert result["signal"]["state"] == "active"
    assert result["would_be_order"]["venue"] == "NXT"
    assert result["outcome"] == "undeterminable"
    assert result["outcome_reason"] == "book_tape_not_read"
    assert readiness["nxt_book_at_decision"] is None

    # No stored data at all: insufficient history, never a fill.
    samsung = by_symbol["005930"]["plan"]
    assert samsung["outcome"] == "no_signal"
    assert samsung["outcome_reason"] == "insufficient_history"
    # Unknown eligibility is not "not eligible".
    assert by_symbol["000270"]["plan"]["outcome"] == "undeterminable"
    assert by_symbol["000270"]["plan"]["outcome_reason"] == "nxt_eligibility_unknown"


def test_non_trading_day_is_unsupported_session() -> None:
    report = _report(trading_day=False)
    assert {row["plan"]["outcome"] for row in report["symbols"]} == {
        "unsupported_session"
    }


def test_open_session_is_flagged() -> None:
    report = _report(generated_at=at_kst(DAY, time(18, 0)))
    assert report["session_closed"] is False


def test_cli_parses_and_normalises_symbols() -> None:
    args = cli.parse_args(
        ["--date", "2026-11-30", "--symbols", "000660, 005930,000660"]
    )
    assert args.symbols == ("000660", "005930")
    assert args.decision_time == time(16, 30)
    with pytest.raises(SystemExit):
        cli.parse_args(["--symbols", "BTC"])


def test_cli_refuses_future_decision_existing_file_and_missing_url(
    tmp_path, monkeypatch, capsys
) -> None:
    tomorrow = (datetime.now(KST) + timedelta(days=1)).date().isoformat()
    assert cli.main(["--date", tomorrow]) == 2
    existing = tmp_path / "report.json"
    existing.write_text("{}")
    assert cli.main(["--date", "2026-11-27", "--out", str(existing)]) == 2
    monkeypatch.delenv("REPLAY_TEST_URL", raising=False)
    assert (
        cli.main(["--date", "2026-11-27", "--database-url-env", "REPLAY_TEST_URL"]) == 2
    )
    assert "REPLAY_TEST_URL is not set" in capsys.readouterr().err


def test_cli_dry_run_prints_and_out_writes_once(tmp_path, monkeypatch, capsys) -> None:
    async def fake_collect(url, symbols, day, decision_at):
        assert url == "postgresql+asyncpg://reader@example/db"
        return {
            "minutes": {"000660": minutes_000660()},
            "daily": {"000660": daily_history()},
            "official": {"000660": OFFICIAL_000660},
            "eligibility": dict.fromkeys(symbols, True),
            "tapes": dict.fromkeys(symbols, NONE_TAPE),
        }

    monkeypatch.setattr(cli, "collect", fake_collect)
    monkeypatch.setenv("REPLAY_TEST_URL", "postgresql+asyncpg://reader@example/db")
    base = [
        "--date",
        "2026-11-30",
        "--symbols",
        "000660",
        "--database-url-env",
        "REPLAY_TEST_URL",
    ]
    assert cli.main(base) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["symbols"][0]["plan"]["outcome"] == "undeterminable"
    out = tmp_path / "replay.json"
    assert cli.main([*base, "--out", str(out)]) == 0
    assert json.loads(out.read_text())["day"] == "2026-11-30"
    assert cli.main([*base, "--out", str(out)]) == 2  # never overwritten


FORBIDDEN = ("brokers", "order", "kis", "toss", "upbit", "mcp_server", "routers")


def test_package_imports_no_broker_order_or_write_surface() -> None:
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                parts = name.split(".")
                assert not any(word in part for part in parts for word in FORBIDDEN), (
                    path.name,
                    name,
                )


def test_reader_sql_is_select_only() -> None:
    source = (PACKAGE / "reader.py").read_text().upper()
    for verb in (
        "INSERT ",
        "UPDATE ",
        "DELETE ",
        "TRUNCATE",
        "ALTER ",
        "CREATE ",
        "DROP ",
    ):
        assert verb not in source, verb

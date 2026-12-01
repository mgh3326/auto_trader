"""CLI of the KR symbol funnel (hk 8013): refusals, json/md rendering, same rows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.services.kr_symbol_funnel import render, rules, service
from scripts import kr_symbol_funnel as cli

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)


def sample_rows() -> list[dict]:
    stages = [
        rules.passed("nxt_eligibility", applies=True),
        rules.blocked("collection_target", "not_targeted", T0, origins=[]),
        rules.unknown("first_minute", "research.kr_candles_1m (no stored minute)"),
    ]
    rows = [*stages, rules.verdict(stages)]
    return [service.wire_row("000660", T0.date(), "nxt_pre", r) for r in rows]


def test_parse_args_validates_symbols_and_sessions() -> None:
    args = cli.parse_args(
        ["--symbols", "005930, 000660,005930", "--date", "2026-12-02"]
    )
    assert args.symbols == ("005930", "000660")
    with pytest.raises(SystemExit):
        cli.parse_args(["--symbols", "nope"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--symbols", "005930", "--sessions", "lunch"])


def test_refuses_without_a_database_url(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["--symbols", "005930"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_refuses_to_overwrite(monkeypatch, tmp_path, capsys) -> None:
    target = tmp_path / "out.md"
    target.write_text("keep")
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    assert cli.main(["--symbols", "005930", "--out", str(target)]) == 2
    assert target.read_text() == "keep"


def test_json_output_is_the_mcp_payload(monkeypatch, capsys) -> None:
    rows = sample_rows()

    async def fake_run(args, url):
        return rows

    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(cli, "run", fake_run)
    assert cli.main(["--symbols", "000660", "--format", "json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(json.dumps(render.payload(rows), default=str))
    assert printed["summary"][0]["reason"] == "not_targeted"
    assert printed["summary"][0]["blocking_stage"] == "collection_target"


def test_markdown_shows_the_verdict_table_and_each_stage(monkeypatch, tmp_path) -> None:
    rows = sample_rows()

    async def fake_run(args, url):
        return rows

    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(cli, "run", fake_run)
    out = tmp_path / "r.md"
    assert cli.main(["--symbols", "000660", "--out", str(out)]) == 0
    text = out.read_text()
    assert "### Verdict per symbol and session" in text
    assert (
        "| 000660 | 2026-12-01 | nxt_pre | blocked | not_targeted | collection_target |"
        in text
    )
    assert "missing: research.kr_candles_1m" in text


def test_first_quotes_read_only_nxt_tapes(monkeypatch, tmp_path) -> None:
    quote = SimpleQuote(T0 + timedelta(seconds=5))
    tape = SimpleTape("available", [quote])
    monkeypatch.setattr(
        "app.services.kr_session_replay.book_tape.read_book_tape",
        lambda root, day, symbols: {"005930": tape},
    )
    got = cli.first_quotes(tmp_path, T0.date(), ("005930", "000660"), [])
    assert got[("005930", "regular")] == (None, "not_applicable:tape_is_nxt_only")
    assert got[("000660", "nxt_pre")][1].startswith("book_tape:")
    assert got[("005930", "nxt_pre")][1] in {"book_tape", "book_tape:no_quote"}


class SimpleQuote:
    def __init__(self, received_at):
        self.received_at = received_at


class SimpleTape:
    reason = None

    def __init__(self, status, quotes):
        self.status = status
        self.quotes = quotes

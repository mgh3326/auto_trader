"""CLI behaviour without a database: argument checks, recorder-only fills, and
error output that never prints a database URL (hk 7591)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from research.upbit_virtual_fill import cli
from research.upbit_virtual_fill import contracts as c
from tests.research.upbit_virtual_fill.test_books import frame, unit, write_day

pytestmark = pytest.mark.unit

SECRET_URL = "postgresql+asyncpg://user:hunter2@db.example/auto_trader"


def _decisions(path: Path, *items: dict) -> Path:
    path.write_text(json.dumps({"decisions": list(items)}), encoding="utf-8")
    return path


def test_recorder_mode_needs_a_recorder_root() -> None:
    with pytest.raises(SystemExit):
        cli.main(["fill", "--decisions", "x.json", "--book-source", "recorder"])


def test_retro_rejects_a_malformed_date_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", SECRET_URL)
    assert cli.main(["retro", "--date", "2026-13-40"]) == 2
    err = capsys.readouterr().err
    assert "YYYY-MM-DD" in err
    assert "hunter2" not in err


def test_retro_rejects_bad_symbols(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["retro", "--date", "2026-11-30", "--symbols", "eul,bad-sym"]) == 2
    assert "base symbols" in capsys.readouterr().err


def test_missing_database_variable_names_the_variable_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["retro", "--date", "2026-11-30"]) == 2
    err = capsys.readouterr().err
    assert "DATABASE_URL" in err
    assert "hunter2" not in err


def test_recorder_fill_runs_without_any_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = tmp_path / "recordings"
    write_day(
        root,
        [frame("2026-11-30T00:59:59.500000000Z", unit("100", "99", "2", "3"))],
    )
    decisions = _decisions(
        tmp_path / "decisions.json",
        {
            "id": "buy-1",
            "market": "KRW-BTC",
            "side": "buy",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": "101",
            "quantity": "1",
            "available_krw": "1000000",
        },
        {
            "id": "sell-1",
            "market": "KRW-BTC",
            "side": "sell",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": "98",
            "quantity": "1",
            "holdings": {
                "quantity": "0",
                "confirmed_at": "2026-11-30T00:00:00+00:00",
                "source": "snapshot",
            },
        },
    )
    out = tmp_path / "report.json"
    code = cli.main(
        [
            "fill",
            "--decisions",
            str(decisions),
            "--recorder-root",
            str(root),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["rules_version"] == c.RULES_VERSION
    assert report["book_sources_consulted"] == ["recorder_frame"]
    buy_result, sell_result = report["results"]
    assert buy_result["outcome"] == c.OUTCOME_FILLED
    assert buy_result["filled_quantity"] == "1"
    assert buy_result["fill_price"] == "100"
    assert buy_result["cash_flow_krw"] == "-100.05"
    assert sell_result["outcome"] == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    assert report["summary"]["outcomes"][c.OUTCOME_FILLED] == 1
    assert "deeper book levels" in " ".join(report["not_modeled"])


def test_auto_mode_without_a_book_and_without_a_database_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    decisions = _decisions(
        tmp_path / "decisions.json",
        {
            "id": "buy-1",
            "market": "KRW-ETH",
            "side": "buy",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": "5",
            "quantity": "1",
            "available_krw": "1000",
        },
    )
    assert cli.main(["fill", "--decisions", str(decisions)]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_bad_decision_file_is_an_input_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _decisions(
        tmp_path / "decisions.json",
        {
            "id": "b",
            "market": "KRW-BTC",
            "side": "buy",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": 100.0,
            "quantity": "1",
            "available_krw": "1000",
        },
    )
    assert (
        cli.main(["fill", "--decisions", str(bad), "--recorder-root", str(tmp_path)])
        == 2
    )
    assert "decimal string" in capsys.readouterr().err


def test_reports_inside_the_repository_checkout_are_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", SECRET_URL)
    inside = cli._REPO_ROOT / "tmp-report.json"
    assert cli.main(["retro", "--date", "2026-11-30", "--out", str(inside)]) == 2
    assert "outside the repository checkout" in capsys.readouterr().err
    assert not inside.exists()


class _StubEngine:
    async def dispose(self) -> None:
        return None


class _StubSession:
    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _stub_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_engine", lambda env_name: _StubEngine())

    async def read_only(engine):
        return _StubSession()

    monkeypatch.setattr(cli, "_read_only", read_only)


def test_retro_wiring_reads_each_source_for_the_requested_markets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_database(monkeypatch)
    seen: dict[str, object] = {}

    async def bars(session, markets, day_start, day_end):
        seen["bars"] = (list(markets), day_start.isoformat(), day_end.isoformat())
        return {}

    async def known(session, markets):
        seen["known"] = list(markets)
        return set()

    async def first(session, markets, day_start, day_end):
        seen["first"] = list(markets)
        return {}, {}

    async def notices(session, bases):
        seen["notices"] = list(bases)
        return {}

    monkeypatch.setattr(cli, "load_bars", bars)
    monkeypatch.setattr(cli, "load_known_instruments", known)
    monkeypatch.setattr(cli, "load_first_candidate_rows", first)
    monkeypatch.setattr(cli, "load_notices", notices)
    out = tmp_path / "retro.json"
    code = cli.main(
        [
            "retro",
            "--date",
            "2026-11-30",
            "--symbols",
            "geod,eul",
            "--format",
            "json",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    assert seen["bars"] == (
        ["KRW-EUL", "KRW-GEOD"],
        "2026-11-30T00:00:00+09:00",
        "2026-12-01T00:00:00+09:00",
    )
    assert seen["known"] == ["KRW-EUL", "KRW-GEOD"]
    assert seen["first"] == ["KRW-EUL", "KRW-GEOD"]
    assert seen["notices"] == ["EUL", "GEOD"]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [e["symbol"] for e in report["symbols"]] == ["EUL", "GEOD"]
    assert report["symbols"][0]["candidate_capture"]["status"] == "not_in_any_snapshot"


def test_fill_snapshot_path_is_labelled_and_never_claims_a_quantity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    _stub_database(monkeypatch)

    async def snapshot_top(session, market, at, floor):
        return {
            "best_bid": Decimal("99"),
            "best_ask": Decimal("100"),
            "book_received_at": datetime(2026, 11, 30, 0, 59, 59, tzinfo=UTC),
            "payload": {},
        }

    monkeypatch.setattr(cli, "load_snapshot_top_at", snapshot_top)
    decisions = _decisions(
        tmp_path / "decisions.json",
        {
            "id": "buy-1",
            "market": "KRW-BTC",
            "side": "buy",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": "101",
            "quantity": "1",
            "available_krw": "1000000",
        },
    )
    out = tmp_path / "fills.json"
    assert cli.main(["fill", "--decisions", str(decisions), "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["book_sources_consulted"] == ["stored_snapshot"]
    result = report["results"][0]
    assert result["book_source"] == c.SOURCE_SNAPSHOT
    assert result["outcome"] == c.OUTCOME_SIZE_UNKNOWN
    assert result["filled_quantity"] is None


def test_a_stale_recorder_frame_does_not_mask_a_usable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from decimal import Decimal

    _stub_database(monkeypatch)
    root = tmp_path / "recordings"
    # Recorder frame 6 s before the decision: too old to judge it.
    write_day(
        root, [frame("2026-11-30T00:59:54.000000000Z", unit("100", "99", "2", "3"))]
    )

    async def snapshot_top(session, market, at, floor):
        return {
            "best_bid": Decimal("99"),
            "best_ask": Decimal("100"),
            "book_received_at": at - timedelta(seconds=1),
            "payload": {},
        }

    monkeypatch.setattr(cli, "load_snapshot_top_at", snapshot_top)
    decisions = _decisions(
        tmp_path / "decisions.json",
        {
            "id": "buy-1",
            "market": "KRW-BTC",
            "side": "buy",
            "decided_at": "2026-11-30T01:00:00+00:00",
            "limit_price": "101",
            "quantity": "1",
            "available_krw": "1000000",
        },
    )
    out = tmp_path / "fills.json"
    code = cli.main(
        [
            "fill",
            "--decisions",
            str(decisions),
            "--recorder-root",
            str(root),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    result = json.loads(out.read_text(encoding="utf-8"))["results"][0]
    assert result["book_source"] == c.SOURCE_SNAPSHOT
    assert result["outcome"] == c.OUTCOME_SIZE_UNKNOWN

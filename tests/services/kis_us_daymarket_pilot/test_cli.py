"""CLI argument surface and exit codes of scripts/kis_us_daymarket_pilot.py."""

import json

import pytest

from app.services.kis_us_daymarket_pilot.limits import SYMBOLS
from scripts import kis_us_daymarket_pilot as cli


def test_run_once_requires_a_locked_symbol():
    assert cli.parse_args(["run-once", "--symbol", "SPLG"]).confirm is False
    assert cli.parse_args(["run-once", "--symbol", "NVDA", "--confirm"]).confirm
    assert cli.parse_args(["run-once", "--symbol", "AAPL"]).symbol == "AAPL"
    with pytest.raises(SystemExit):
        cli.parse_args(["run-once", "--symbol", "ZZZZ"])


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_run_once_cli_accepts_every_locked_symbol(symbol):
    assert cli.parse_args(["run-once", "--symbol", symbol]).symbol == symbol


def test_no_flag_raises_a_limit():
    for name in ("--quantity", "--max-orders", "--price-cap", "--loss-limit"):
        with pytest.raises(SystemExit):
            cli.parse_args(["run-once", "--symbol", "NVDA", name, "2"])


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("round_complete", 0),
        ("unresolved_send", 2),
        ("position_carried", 2),
        ("new_order_blocked", 0),
        ("recovery_required", 2),
    ],
)
def test_exit_codes(monkeypatch, capsys, status, code):
    async def fake_execute(args):
        return {"status": status}

    monkeypatch.setattr(cli, "execute", fake_execute)
    assert cli.main(["status"]) == code
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_errors_are_reported_by_type_only(monkeypatch, capsys):
    async def boom(args):
        raise PermissionError("secret detail")

    monkeypatch.setattr(cli, "execute", boom)
    assert cli.main(["kill"]) == 2
    out = capsys.readouterr().out
    assert "secret" not in out and "PermissionError" in out


def test_blocked_sell_with_open_position_exits_nonzero(monkeypatch):
    async def fake_execute(args):
        return {
            "status": "new_order_blocked",
            "reason": "window_closed_at_dispatch",
            "position_carried": True,
        }

    monkeypatch.setattr(cli, "execute", fake_execute)
    assert cli.main(["run-once", "--symbol", "NVDA", "--confirm"]) == 2

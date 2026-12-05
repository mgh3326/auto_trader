"""hk 8495: CLI refusals and JSON output of the add-on arm retrospective."""

import json
from pathlib import Path

import pytest

from app.services.retro_v1.envelope import RetroReadError
from app.services.upbit_addon_arm_retro import report
from scripts import upbit_addon_arm_retro as cli

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "docs/research/8495-upbit-addon-conditions-2026-12-05.json"
ARGS = [
    "--from",
    "2026-12-05T19:10:00+09:00",
    "--to",
    "2026-12-05T21:00:00+09:00",
    "--conditions",
    str(EXAMPLE),
]


@pytest.fixture
def stored(monkeypatch):
    """Evaluate the real report builder over an empty store."""

    async def read(conditions, window):
        return report.build_report(conditions, window, {}, [])

    monkeypatch.setattr(cli, "_read", read)


def test_prints_the_report_as_json(stored, capsys):
    assert cli.main(ARGS) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["schema"] == "upbit-addon-arm-retro/v1"
    assert len(printed["coins"]) == 5
    assert set(printed["coins"][0]["arms"]) == {
        "price_touch",
        "recovery_retest",
        "cash",
    }


def test_writes_a_new_file_and_never_overwrites(stored, tmp_path, capsys):
    out = tmp_path / "retro.json"

    assert cli.main([*ARGS, "--out", str(out)]) == 0
    first = out.read_text("utf-8")
    assert json.loads(first)["real_fills"]["state"] == "none"
    assert cli.main([*ARGS, "--out", str(out)]) == 2
    assert out.read_text("utf-8") == first
    assert "exists" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--from", "2026-12-05T19:00:00+09:00", *ARGS[2:]],  # before decided_at
        ["--from", "2026-12-05T19:10:00", *ARGS[2:]],  # no offset
        [*ARGS[:4], "--conditions", "/nonexistent.json"],
    ],
)
def test_refuses_input_before_reading(args, monkeypatch, capsys):
    async def read(conditions, window):
        raise AssertionError("must not read")

    monkeypatch.setattr(cli, "_read", read)

    assert cli.main(args) == 2
    assert capsys.readouterr().err.startswith("refused:")


def test_a_failed_read_exits_one_without_details(monkeypatch, capsys):
    async def read(conditions, window):
        raise RetroReadError("upstream_unavailable")

    monkeypatch.setattr(cli, "_read", read)

    assert cli.main(ARGS) == 1
    assert capsys.readouterr().err == "read failed: RetroReadError\n"

"""hk 8655: the US mover snapshot retention CLI (input handling, no database)."""

import asyncio
import json

import pytest

from scripts import prune_us_momentum_snapshots as cli

pytestmark = pytest.mark.unit


def test_database_url_env_is_required() -> None:
    with pytest.raises(SystemExit):
        cli._parser().parse_args([])


def test_default_is_a_preview_with_the_minimum_keep_window() -> None:
    args = cli._parser().parse_args(["--database-url-env", "DATABASE_URL"])
    assert args.commit is False
    assert args.keep_days == 7


@pytest.mark.parametrize("keep_days", ["0", "6", "-1"])
def test_keep_days_below_seven_is_an_input_error(
    keep_days: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@h/db")
    args = cli._parser().parse_args(
        ["--database-url-env", "DATABASE_URL", "--keep-days", keep_days]
    )
    assert asyncio.run(cli._main_async(args)) == 1
    err = capsys.readouterr().err
    assert json.loads(err)["status"] == "input_error"
    assert "secret" not in err


def test_missing_or_foreign_urls_are_refused_without_echoing_them(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOPE_URL", raising=False)
    args = cli._parser().parse_args(["--database-url-env", "NOPE_URL"])
    assert asyncio.run(cli._main_async(args)) == 1
    monkeypatch.setenv("SQLITE_URL", "sqlite:///secret.db")
    args = cli._parser().parse_args(["--database-url-env", "SQLITE_URL"])
    assert asyncio.run(cli._main_async(args)) == 1
    assert "secret" not in capsys.readouterr().err


def test_the_url_is_normalised_to_asyncpg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/db")
    assert cli._database_url("DATABASE_URL").startswith("postgresql+asyncpg://")

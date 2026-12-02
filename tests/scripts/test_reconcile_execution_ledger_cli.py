# tests/scripts/test_reconcile_execution_ledger_cli.py
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

import scripts.reconcile_execution_ledger as cli


def test_parse_args_accepts_explicit_date_window(monkeypatch):
    monkeypatch.setattr(
        "sys.argv",
        [
            "reconcile_execution_ledger.py",
            "--broker",
            "kis",
            "--start-date",
            "2026-02-01",
            "--end-date",
            "2026-02-08",
            "--max-pages",
            "25",
        ],
    )

    args = cli.parse_args()
    start_at, end_at = cli.resolve_window_args(args)

    assert start_at == datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    assert end_at == datetime(2026, 2, 8, 23, 59, 59, 999999, tzinfo=UTC)
    assert args.max_pages == 25


@pytest.mark.asyncio
async def test_main_commits_dry_run_audit_row(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        [
            "reconcile_execution_ledger.py",
            "--broker",
            "kis",
            "--dry-run",
        ],
    )

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.__aexit__.return_value = None
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(cli, "ExecutionLedgerRepository", lambda db: db)

    class FakeDiff:
        def model_dump(self, *, mode: str) -> dict[str, object]:
            assert mode == "json"
            return {"ok": True}

    class FakeReconciler:
        def __init__(self, repository: object) -> None:
            assert repository is session

        async def run(self, broker: str, **kwargs: object) -> FakeDiff:
            assert broker == "kis"
            assert kwargs["dry_run"] is True
            return FakeDiff()

    monkeypatch.setattr(cli, "ExecutionLedgerReconciler", FakeReconciler)

    rc = await cli._main()

    assert rc == 0
    assert '"ok": true' in capsys.readouterr().out
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_main_commits_dry_run_audit_row_on_reconcile_error(monkeypatch):
    monkeypatch.setattr(
        "sys.argv",
        [
            "reconcile_execution_ledger.py",
            "--broker",
            "upbit",
            "--dry-run",
        ],
    )

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.__aexit__.return_value = None
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(cli, "ExecutionLedgerRepository", lambda db: db)

    class FakeReconciler:
        def __init__(self, repository: object) -> None:
            assert repository is session

        async def run(self, broker: str, **kwargs: object) -> None:
            assert broker == "upbit"
            assert kwargs["dry_run"] is True
            raise RuntimeError("filled-orders fetch returned errors")

    monkeypatch.setattr(cli, "ExecutionLedgerReconciler", FakeReconciler)

    with pytest.raises(RuntimeError, match="filled-orders fetch returned errors"):
        await cli._main()

    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


def _argv(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["reconcile_execution_ledger.py", *args])


def test_markets_default_is_none_meaning_both(monkeypatch):
    _argv(monkeypatch, "--broker", "kis")
    assert cli.parse_args().markets is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("kr", ("kr",)),
        ("us", ("us",)),
        ("kr,us", ("kr", "us")),
        ("us,kr", ("kr", "us")),
    ],
)
def test_markets_option_accepts_kr_us_and_both(monkeypatch, raw, expected):
    _argv(monkeypatch, "--broker", "kis", "--markets", raw)
    assert cli.parse_args().markets == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["--broker", "kis", "--markets", "jp"],
        ["--broker", "kis", "--markets", ""],
        ["--broker", "upbit", "--markets", "kr"],
    ],
)
def test_markets_option_rejects_bad_values_and_upbit(monkeypatch, argv):
    _argv(monkeypatch, *argv)
    with pytest.raises(SystemExit) as exc:
        cli.parse_args()
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_main_passes_markets_to_the_reconciler(monkeypatch):
    _argv(monkeypatch, "--broker", "kis", "--markets", "kr", "--dry-run")
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.__aexit__.return_value = None
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(cli, "ExecutionLedgerRepository", lambda db: db)
    seen = {}

    class FakeDiff:
        def model_dump(self, *, mode: str) -> dict[str, object]:
            return {}

    class FakeReconciler:
        def __init__(self, repository: object) -> None: ...

        async def run(self, broker: str, **kwargs: object) -> FakeDiff:
            seen.update(kwargs)
            return FakeDiff()

    monkeypatch.setattr(cli, "ExecutionLedgerReconciler", FakeReconciler)

    assert await cli._main() == 0
    assert seen["markets"] == ("kr",)


@pytest.mark.parametrize("broker,markets", [("upbit", None), ("kis", "us")])
def test_mock_reconciliation_rejects_non_domestic_scope(monkeypatch, broker, markets):
    argv = ["--broker", broker, "--kis-mock"]
    if markets is not None:
        argv += ["--markets", markets]
    _argv(monkeypatch, *argv)
    with pytest.raises(SystemExit) as exc:
        cli.parse_args()
    assert exc.value.code == 2


def test_mock_reconciliation_is_explicit_and_dry_run_by_default(monkeypatch):
    _argv(monkeypatch, "--broker", "kis", "--kis-mock")
    args = cli.parse_args()
    assert args.kis_mock and not args.commit

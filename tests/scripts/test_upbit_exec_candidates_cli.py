"""Manual CLI for the Upbit candidate snapshot (hk 7356)."""

from __future__ import annotations

import pytest

from scripts import upbit_exec_candidates as cli

pytestmark = pytest.mark.unit


def test_dry_run_is_the_default() -> None:
    args = cli.parse_args([])
    assert args.dry_run is True and args.limit == 10
    assert cli.parse_args(["--commit", "--limit", "30"]).dry_run is False


@pytest.mark.parametrize(
    "argv", [["--limit", "0"], ["--limit", "31"], ["--dry-run", "--commit"]]
)
def test_bad_arguments_exit(argv) -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(argv)


@pytest.mark.asyncio
async def test_dry_run_never_stores(monkeypatch) -> None:
    from datetime import UTC, datetime

    from app.services.upbit_exec_candidates import service

    class _Session:
        rolled_back = False

        async def rollback(self) -> None:
            self.rolled_back = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

    now = datetime(2030, 3, 4, 9, 8, 30, tzinfo=UTC)

    def _built() -> service.BuiltSnapshot:
        return service.BuiltSnapshot(
            observed_at=now,
            anchor_at=service.anchor_for(now),
            rows=[],
            universe_size=0,
            benchmark_known=False,
            notice_feed={"state": "empty", "newest_received_at": None},
        )

    session = _Session()
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", lambda: session)

    async def build(session, *, limit):
        return _built()

    async def persist(*args, **kwargs):
        raise AssertionError("dry run must not store")

    monkeypatch.setattr(service, "build_snapshot", build)
    monkeypatch.setattr(service, "persist", persist)
    report = await cli._run(cli.parse_args([]))
    assert report["mode"] == "dry_run" and report["snapshot_id"] is None
    assert session.rolled_back is True

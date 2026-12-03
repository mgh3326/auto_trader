from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.schemas.execution_ledger import (
    ExecutionLedgerCommitDisabledError,
    ExecutionLedgerUpsert,
)
from app.services.execution_ledger.reconciler import ExecutionLedgerReconciler


class FakeRepo:
    def __init__(self, status: str = "inserted") -> None:
        self.status = status
        self.upserts: list[ExecutionLedgerUpsert] = []
        self.runs = []

    async def classify_fill(self, fill: ExecutionLedgerUpsert) -> str:
        await asyncio.sleep(0)
        return self.status

    async def upsert_fill(self, fill: ExecutionLedgerUpsert) -> tuple[str, int]:
        await asyncio.sleep(0)
        self.upserts.append(fill)
        return self.status, 42

    def record_run(self, run) -> None:  # noqa: ANN001
        self.runs.append(run)


async def fake_fetcher(**_kwargs):  # noqa: ANN003
    await asyncio.sleep(0)
    return {
        "orders": [
            {
                "symbol": "BTC",
                "raw_symbol": "KRW-BTC",
                "instrument_type": "crypto",
                "side": "buy",
                "price": 100,
                "quantity": 2,
                "total_amount": 200,
                "fee": 1,
                "currency": "KRW",
                "account": "upbit",
                "order_id": "ord-1",
                "filled_at": datetime(2026, 5, 13, tzinfo=UTC).isoformat(),
                "fill_seq": 0,
                "venue": "upbit_krw",
                "raw_payload_json": {"safe": True},
            }
        ]
    }


@pytest.mark.asyncio
async def test_reconciler_dry_run_classifies_without_upsert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=False),
    )
    repo = FakeRepo(status="inserted")

    diff = await ExecutionLedgerReconciler(repo, fetcher=fake_fetcher).run(
        "upbit", dry_run=True
    )

    assert diff.would_insert == 1
    assert diff.committed_insert == 0
    assert repo.upserts == []
    assert len(repo.runs) == 1
    assert repo.runs[0].dry_run is True


@pytest.mark.asyncio
async def test_reconciler_commit_requires_disabled_by_default_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=False),
    )

    with pytest.raises(ExecutionLedgerCommitDisabledError):
        await ExecutionLedgerReconciler(FakeRepo(), fetcher=fake_fetcher).run(
            "upbit", dry_run=False
        )


@pytest.mark.asyncio
async def test_reconciler_commit_when_flag_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=True),
    )
    repo = FakeRepo(status="inserted")

    diff = await ExecutionLedgerReconciler(repo, fetcher=fake_fetcher).run(
        "upbit", dry_run=False
    )

    assert diff.committed_insert == 1
    assert len(repo.upserts) == 1
    assert repo.upserts[0].filled_qty == Decimal("2")


@pytest.mark.asyncio
async def test_reconciler_passes_explicit_window_to_fetcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=False),
    )
    captured: dict[str, object] = {}

    async def fetcher(**kwargs):  # noqa: ANN003
        captured.update(kwargs)
        return {"orders": []}

    start_at = datetime(2026, 2, 1, tzinfo=UTC)
    end_at = datetime(2026, 2, 8, tzinfo=UTC)
    repo = FakeRepo(status="inserted")

    await ExecutionLedgerReconciler(repo, fetcher=fetcher).run(
        "kis",
        start_at=start_at,
        end_at=end_at,
        max_pages=25,
        dry_run=True,
    )

    assert captured["start_at"] == start_at
    assert captured["end_at"] == end_at
    assert captured["max_pages"] == 25
    assert repo.runs[0].window_start == start_at
    assert repo.runs[0].window_end == end_at


@pytest.mark.asyncio
async def test_reconciler_rejects_fetch_errors_and_records_failed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=False),
    )

    async def fetcher(**_kwargs):  # noqa: ANN003
        await asyncio.sleep(0)
        return {
            "orders": [],
            "errors": [{"market": "crypto", "error": "truncated window"}],
        }

    repo = FakeRepo(status="inserted")

    with pytest.raises(RuntimeError, match="crypto.*truncated window"):
        await ExecutionLedgerReconciler(repo, fetcher=fetcher).run(
            "upbit", dry_run=True
        )

    assert len(repo.runs) == 1
    assert "crypto" in repo.runs[0].error_summary
    assert "truncated window" in repo.runs[0].error_summary


@pytest.mark.asyncio
async def test_reconciler_skips_malformed_filled_at_with_one_run_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=False),
    )

    async def fetcher(**_kwargs):  # noqa: ANN003
        return {
            "orders": [
                {
                    "symbol": "214150",
                    "raw_symbol": "214150",
                    "instrument_type": "equity_kr",
                    "side": "sell",
                    "price": "100000",
                    "quantity": "2",
                    "total_amount": "200000",
                    "currency": "KRW",
                    "account": "kis",
                    "order_id": f"bad-filled-at-{index}",
                    "filled_at": "not-a-timestamp",
                }
                for index in range(2)
            ]
        }

    with caplog.at_level("WARNING"):
        diff = await ExecutionLedgerReconciler(FakeRepo(), fetcher=fetcher).run(
            "kis", dry_run=True
        )

    assert diff.would_insert == 0
    warnings = [r.message for r in caplog.records if "malformed filled_at" in r.message]
    assert warnings == ["execution ledger skipped 2 malformed filled_at row(s)"]


# --- hk 7902: per-market KIS runs ------------------------------------------


def _kis_row(**overrides):  # noqa: ANN003, ANN202
    row = {
        "symbol": "005930",
        "raw_symbol": "005930",
        "instrument_type": "equity_kr",
        "side": "buy",
        "price": "70000",
        "quantity": "1",
        "total_amount": "70000",
        "fee": "0",
        "currency": "KRW",
        "account": "kis",
        "order_id": "0001234",
        "filled_at": datetime(2026, 12, 1, 8, 18, tzinfo=UTC).isoformat(),
        "fill_seq": 0,
        "venue": "krx",
    }
    row.update(overrides)
    return row


def _no_commit_gate(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> None:
    monkeypatch.setattr(
        "app.services.execution_ledger.reconciler.settings",
        SimpleNamespace(EXECUTION_LEDGER_COMMIT_ENABLED=enabled),
    )


def _us_erroring_fetcher(seen: list[str]):  # noqa: ANN202
    """Fetch like the real service: a requested ``us`` market fails."""

    async def fetcher(**kwargs):  # noqa: ANN003
        await asyncio.sleep(0)
        markets = kwargs["markets"]
        seen.append(markets)
        result = {"orders": [_kis_row()], "errors": []}
        if "us" in markets.split(","):
            result["errors"] = [
                {
                    "market": "us",
                    "error": "KIS overseas daily order history incomplete: "
                    "full inquiry restarts exhausted at page=2",
                }
            ]
        return result

    return fetcher


@pytest.mark.asyncio
async def test_kr_only_run_succeeds_books_kr_and_records_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_commit_gate(monkeypatch)
    seen: list[str] = []
    repo = FakeRepo(status="inserted")

    diff = await ExecutionLedgerReconciler(
        repo, fetcher=_us_erroring_fetcher(seen)
    ).run("kis", dry_run=False, markets=("kr",))

    assert seen == ["kr"]
    assert diff.committed_insert == 1
    assert len(repo.upserts) == 1
    assert repo.upserts[0].instrument_type == "equity_kr"
    assert len(repo.runs) == 1
    assert repo.runs[0].error_summary is None
    assert repo.runs[0].notes == "markets=kr"


@pytest.mark.asyncio
async def test_default_kis_run_still_fails_on_a_us_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_commit_gate(monkeypatch)
    seen: list[str] = []
    repo = FakeRepo(status="inserted")

    with pytest.raises(RuntimeError, match="markets=kr,us.*us: KIS overseas"):
        await ExecutionLedgerReconciler(repo, fetcher=_us_erroring_fetcher(seen)).run(
            "kis", dry_run=False
        )

    assert seen == ["kr,us"]
    assert repo.upserts == []
    assert "us: KIS overseas" in repo.runs[0].error_summary
    assert repo.runs[0].notes == "markets=kr,us"


@pytest.mark.asyncio
async def test_us_only_run_and_dry_run_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_commit_gate(monkeypatch, enabled=False)
    seen: list[str] = []

    async def fetcher(**kwargs):  # noqa: ANN003
        seen.append(kwargs["markets"])
        return {"orders": []}

    repo = FakeRepo()
    await ExecutionLedgerReconciler(repo, fetcher=fetcher).run(
        "kis", dry_run=True, markets=["us"]
    )

    assert seen == ["us"]
    assert repo.runs[0].notes == "commit disabled; markets=us"


@pytest.mark.asyncio
async def test_markets_selection_is_validated_before_any_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_commit_gate(monkeypatch)
    seen: list[str] = []

    async def fetcher(**kwargs):  # noqa: ANN003
        seen.append(kwargs["markets"])
        return {"orders": []}

    repo = FakeRepo()
    reconciler = ExecutionLedgerReconciler(repo, fetcher=fetcher)
    with pytest.raises(ValueError):
        await reconciler.run("upbit", dry_run=True, markets=("kr",))
    with pytest.raises(ValueError):
        await reconciler.run("kis", dry_run=True, markets=("jp",))

    assert seen == []
    assert repo.runs == []

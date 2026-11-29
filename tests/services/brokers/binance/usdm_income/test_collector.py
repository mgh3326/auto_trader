"""Paging, filtering, dedupe and dry-run/commit of ``collect_income`` (hk 7369)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from app.services.brokers.binance.futures_demo.dto import (
    FuturesDemoIncomeEntry,
    FuturesDemoIncomeResult,
)
from app.services.brokers.binance.usdm_income import (
    HoldingWindow,
    collect_income,
    income_time_ms_to_dt,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

T0 = dt.datetime(2026, 11, 20, 0, 0, tzinfo=dt.UTC)
T0_MS = int(T0.timestamp() * 1000)
RECEIVED = T0 + dt.timedelta(hours=9)


def _entry(
    tran_id: str,
    *,
    income_type: str = "FUNDING_FEE",
    symbol: str | None = "XRPUSDT",
    income: str = "-0.5",
    time_ms: int,
) -> FuturesDemoIncomeEntry:
    return FuturesDemoIncomeEntry(
        tran_id=tran_id,
        income_type=income_type,
        symbol=symbol,
        income=Decimal(income),
        asset="USDT",
        time_ms=time_ms,
    )


def _window() -> HoldingWindow:
    return HoldingWindow(
        signal_key="sig-1",
        symbol="XRPUSDT",
        side="BUY",
        entered_at=T0,
        exit_at=T0 + dt.timedelta(hours=8),
    )


class FakeClient:
    """Scripted pages; records every call's start_time_ms and limit."""

    def __init__(self, pages: list[list[FuturesDemoIncomeEntry]]) -> None:
        self._pages = list(pages)
        self.calls: list[int] = []
        self.limits: list[int] = []

    async def get_income_history(
        self,
        *,
        start_time_ms: int,
        end_time_ms: int | None = None,
        limit: int = 1000,
        symbol: str | None = None,
        income_type: str | None = None,
    ) -> FuturesDemoIncomeResult:
        self.calls.append(start_time_ms)
        self.limits.append(limit)
        page = self._pages.pop(0) if self._pages else []
        return FuturesDemoIncomeResult(entries=tuple(page))


async def test_dry_run_reports_without_writing() -> None:
    client = FakeClient(
        [
            [
                _entry("t1", time_ms=T0_MS + 60_000),
                _entry("t2", income_type="COMMISSION", time_ms=T0_MS + 120_000),
            ]
        ]
    )
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
    )
    assert report.inserted is None
    assert report.pages == 1
    assert report.fetched == 2 and report.kept == 2
    assert report.matched == 2 and report.unattributed == 0
    assert report.truncated is False
    # Binance retains ~3 months of income history: a recent window is not
    # retention-limited and the floor is reported for transparency.
    assert report.retention_limited is False
    assert report.retention_floor_ms == (T0_MS + 3600_000) - 90 * 24 * 3600 * 1000
    assert report.summary.positions[0].signal_key == "sig-1"
    assert report.summary.positions[0].funding_fee == Decimal("-0.5")


async def test_retention_limited_range_is_flagged() -> None:
    # A --from-time older than the provider's ~3-month retention is reported
    # explicitly: attempted coverage may exceed what Binance still serves.
    old_ms = T0_MS - 120 * 24 * 3600 * 1000
    client = FakeClient([[]])
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=old_ms,
        to_ms=T0_MS,
        received_at=RECEIVED,
        limit=10,
    )
    assert report.retention_limited is True
    assert report.retention_floor_ms == T0_MS - 90 * 24 * 3600 * 1000
    payload = report.to_json_dict()
    assert payload["retention_limited"] is True


async def test_commit_passes_row_dicts_to_the_writer() -> None:
    client = FakeClient([[_entry("t1", time_ms=T0_MS + 60_000)]])
    written: list[dict] = []

    async def writer(rows):
        written.extend(rows)
        return len(rows)

    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
        writer=writer,
    )
    assert report.inserted == 1
    row = written[0]
    assert row["tran_id"] == "t1"
    assert row["income_type"] == "FUNDING_FEE"
    assert row["signal_key"] == "sig-1"
    assert row["attribution"] == "matched"
    assert row["income_time"] == income_time_ms_to_dt(T0_MS + 60_000)
    assert row["first_received_at"] == RECEIVED


async def test_pages_forward_by_provider_time_and_dedupes_boundary_rows() -> None:
    # Page 1 is full (== limit) so paging continues; page 2 repeats the last
    # row of page 1 (inclusive startTime) plus one new row.
    shared = _entry("t2", time_ms=T0_MS + 2_000)
    client = FakeClient(
        [
            [
                _entry("t1", time_ms=T0_MS + 1_000),
                shared,
            ],
            [shared, _entry("t3", time_ms=T0_MS + 3_000)],
        ]
    )
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=2,
    )
    # Page 2 is also full (== limit), so a third fetch proves the end.
    assert client.calls == [T0_MS, T0_MS + 2_000, T0_MS + 3_000]
    assert report.pages == 3
    # t2 was fetched on both pages but counts once.
    assert report.fetched == 3 and report.kept == 3


async def test_non_kept_income_types_are_counted_and_dropped() -> None:
    client = FakeClient(
        [
            [
                _entry("t1", time_ms=T0_MS + 1_000),
                _entry(
                    "x1",
                    income_type="TRANSFER",
                    symbol=None,
                    income="100",
                    time_ms=T0_MS + 2_000,
                ),
                _entry(
                    "x2",
                    income_type="WELCOME_BONUS",
                    symbol=None,
                    income="5",
                    time_ms=T0_MS + 3_000,
                ),
            ]
        ]
    )
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
    )
    assert report.fetched == 3
    assert report.kept == 1
    assert report.skipped_by_type == {"TRANSFER": 1, "WELCOME_BONUS": 1}
    # The kept row is inside the window; the dropped types are not stored.
    assert report.matched == 1


async def test_unmatched_rows_are_kept_as_unattributed() -> None:
    client = FakeClient([[_entry("t1", symbol="DOGEUSDT", time_ms=T0_MS + 60_000)]])
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
    )
    assert report.kept == 1 and report.matched == 0 and report.unattributed == 1
    assert report.summary.positions == ()
    assert report.summary.unattributed[0].reason == "no_window"
    assert report.summary.unattributed[0].symbol == "DOGEUSDT"


async def test_saturated_timestamp_bucket_retries_at_provider_max() -> None:
    # A full page whose every row sits at the inclusive cursor: more rows may
    # share the millisecond than one page holds. The collector must retry at
    # limit=1000 before paging forward — stepping to start+1 would drop rows.
    same_ms = T0_MS
    first_page = [_entry(f"a{i}", time_ms=same_ms) for i in range(2)]
    second_page = [_entry(f"b{i}", time_ms=same_ms + 1) for i in range(3)]
    client = FakeClient([first_page, second_page])
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=2,
    )
    assert client.calls == [T0_MS, T0_MS]
    assert client.limits == [2, 1000]
    assert report.truncated is False
    # The two a-rows dedupe across the retry; all five unique rows are kept.
    assert report.fetched == 5 and report.kept == 5


async def test_saturated_bucket_at_provider_max_reports_truncated() -> None:
    # Even at limit=1000 the bucket cannot be exhausted (a full page of 1000
    # rows all at the cursor ms): the run is incomplete, never silently clean.
    same_ms = T0_MS
    saturated = [_entry(f"s{i}", time_ms=same_ms) for i in range(1000)]
    client = FakeClient(
        [
            [_entry("a0", time_ms=same_ms), _entry("a1", time_ms=same_ms)],
            saturated,
        ]
    )
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=2,
    )
    assert client.limits == [2, 1000]
    assert report.truncated is True
    assert report.pages == 2


async def test_max_pages_truncates_and_reports() -> None:
    client = FakeClient(
        [
            [_entry("t1", time_ms=T0_MS + 1_000), _entry("t2", time_ms=T0_MS + 2_000)],
            [_entry("t3", time_ms=T0_MS + 3_000)],
        ]
    )
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=2,
        max_pages=1,
    )
    assert report.truncated is True
    assert report.pages == 1
    assert len(client._pages) == 1  # second page never fetched


async def test_empty_first_page_is_a_clean_empty_run() -> None:
    client = FakeClient([[]])
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
    )
    assert report.pages == 1 and report.fetched == 0 and report.truncated is False


async def test_report_serializes_to_json_safe_dict() -> None:
    import json

    client = FakeClient([[_entry("t1", time_ms=T0_MS + 60_000)]])
    report = await collect_income(
        client=client,
        windows=[_window()],
        from_ms=T0_MS,
        to_ms=T0_MS + 3600_000,
        received_at=RECEIVED,
        limit=10,
    )
    payload = report.to_json_dict()
    json.dumps(payload)
    assert payload["kept"] == 1 and payload["inserted"] is None
    assert payload["summary"]["positions"][0]["funding_fee"] == "-0.5"


async def test_validation_errors() -> None:
    client = FakeClient([])
    with pytest.raises(ValueError, match="from_ms"):
        await collect_income(
            client=client,
            windows=[],
            from_ms=T0_MS + 1,
            to_ms=T0_MS,
            received_at=RECEIVED,
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        await collect_income(
            client=client,
            windows=[],
            from_ms=T0_MS,
            to_ms=T0_MS + 1,
            received_at=T0.replace(tzinfo=None),
        )

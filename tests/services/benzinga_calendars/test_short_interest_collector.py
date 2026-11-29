"""US short-interest collector: normalizer key, symbols, batching, revisions (hk 7289).

Every payload here is synthetic (see the fixture's ``_provenance``). Database
round trips belong to CI; these tests use fakes and the pure functions.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.market_events import IngestionRunResult
from app.services.benzinga_calendars import short_interest as si
from app.services.benzinga_calendars.normalizers import normalize_row

pytestmark = pytest.mark.unit

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "benzinga_short_interest"
    / "synthetic_rows.json"
)
OBSERVED = datetime(2026, 3, 25, 12, 0, tzinfo=UTC)


def _rows(symbol: str = "TSTA") -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["shortInterestData"][symbol][
        "data"
    ]


def _normalize(row: dict):
    return normalize_row(
        "short_interest", row, first_received_at=OBSERVED, fetched_at=OBSERVED
    )


# --- normalizer: (symbol, settlementDate) key, recordDate as publication day ----


def test_key_is_symbol_and_settlement_date_not_record_date() -> None:
    normalized = _normalize(_rows()[0])
    assert normalized is not None
    event = normalized.event
    assert event["source_event_id"] == "benzinga:short_interest:TSTA:2026-03-13"
    assert event["event_date"] == date(2026, 3, 24)


def test_record_date_is_the_date_only_publication_fact() -> None:
    event = _normalize(_rows()[0]).event
    assert event["published_date"] == date(2026, 3, 24)
    assert event["published_precision"] == "date"
    assert event.get("published_at") is None


def test_values_are_exact_decimal_text_with_settlement_period() -> None:
    values = {(v["metric_name"], v["period"]): v for v in _normalize(_rows()[0]).values}
    total = values[("short_interest", "2026-03-13")]
    assert total["actual"] == Decimal("1000000")
    assert total["unit"] == "shares"
    prior = values[("short_interest_prior_month", "2026-03-13")]
    assert prior["previous"] == Decimal("900000")
    assert values[("shares_float", "2026-03-13")]["actual"] == Decimal("40000000")
    assert values[("average_daily_volume", "2026-03-13")]["actual"] == Decimal("666667")
    assert values[("short_interest_change_pct_mom", "2026-03-13")]["actual"] == (
        Decimal("11.1")
    )


def test_all_three_dates_and_text_fields_stay_in_the_raw_payload() -> None:
    raw = _normalize(_rows()[0]).event["raw_payload_json"]
    assert raw["recordDate"] == "2026-03-24"
    assert raw["settlementDate"] == "2026-03-13"
    assert raw["exchangeReceiptDate"] == "2026-03-16"
    assert raw["exchange"] == "NNM"


@pytest.mark.parametrize(
    ("drop", "message"),
    [
        ("settlementDate", "settlementDate"),
        ("recordDate", "recordDate"),
        ("symbol", "symbol"),
    ],
)
def test_a_row_missing_a_key_field_is_refused_not_rekeyed(drop, message) -> None:
    row = dict(_rows()[0])
    row.pop(drop)
    with pytest.raises(ValueError, match=message):
        _normalize(row)


def test_a_malformed_settlement_date_is_refused() -> None:
    row = dict(_rows()[0], settlementDate="2026-13-40")
    with pytest.raises(ValueError, match="settlementDate"):
        _normalize(row)


# --- symbol selection -------------------------------------------------------------


def test_select_symbols_normalizes_dedupes_and_keeps_order() -> None:
    selection = si.select_symbols(["brk-b", "AAPL", "aapl", " "], ["BRK/B", "SPY"])
    assert selection.symbols == ("BRK.B", "AAPL", "SPY")
    assert selection.rejected == ()


@pytest.mark.parametrize("token", ["KRW-BTC", "005930", "^GSPC", "USDT-ETH"])
def test_select_symbols_rejects_non_us_tokens(token: str) -> None:
    selection = si.select_symbols([token, "AAPL"])
    assert selection.symbols == ("AAPL",)
    assert selection.rejected == (token,)


def test_select_symbols_treats_empty_tokens_as_absent() -> None:
    assert si.select_symbols(["", "  "]).symbols == ()


# --- batching and window ------------------------------------------------------------


def test_batches_split_at_the_batch_size() -> None:
    symbols = [f"S{n:03d}" for n in range(120)]
    batches = si.build_batches(symbols, 50)
    assert [len(b.split(",")) for b in batches] == [50, 50, 20]
    assert ",".join(batches).split(",") == symbols


@pytest.mark.parametrize("size", [0, si.MAX_BATCH_SIZE + 1])
def test_batch_size_outside_bounds_is_refused(size: int) -> None:
    with pytest.raises(ValueError):
        si.build_batches(["AAPL"], size)


def test_default_window_is_inclusive_and_ends_today() -> None:
    today = date(2026, 11, 29)
    start, end = si.default_window(today)
    assert end == today
    assert (end - start).days + 1 == si.DEFAULT_WINDOW_DAYS
    assert start == today - timedelta(days=199)


# --- batch runner: isolation and bounded error recording -------------------------


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


def _result(status: str, count: int = 1) -> IngestionRunResult:
    return IngestionRunResult(
        source="benzinga",
        category="short_interest",
        market="us",
        partition_date=date(2026, 3, 24),
        status=status,
        event_count=count,
    )


@pytest.mark.asyncio
async def test_a_failing_batch_does_not_stop_the_rest(monkeypatch) -> None:
    calls: list[str] = []

    async def fake_ingest(
        db, category, from_date, to_date, *, symbols, client, skip_succeeded
    ):
        calls.append(symbols)
        assert category == "short_interest"
        assert skip_succeeded is False
        if symbols == "BAD1":
            raise RuntimeError("provider said token=SECRET-VALUE")
        if symbols == "BAD2":
            return [_result("failed", 0)]
        return [_result("pending", 3)]

    monkeypatch.setattr(si, "ingest_benzinga_category_for_range", fake_ingest)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    summary = await si.run_batches(
        batches=["OK1", "BAD1", "BAD2", "OK2"],
        from_date=date(2026, 3, 1),
        to_date=date(2026, 3, 31),
        client=object(),
        session_factory=_Session,
        pause_seconds=2.0,
        sleep=fake_sleep,
    )

    assert calls == ["OK1", "BAD1", "BAD2", "OK2"]
    assert summary.failed_batches == [1, 2]
    assert len(sleeps) == 3 and set(sleeps) == {2.0}
    rendered = json.dumps(summary.as_dict())
    # Only the exception class is recorded: provider text can echo the token.
    assert "RuntimeError" in rendered
    assert "SECRET-VALUE" not in rendered
    partition_failed = summary.batches[2]
    assert partition_failed.error_class == "partition_failed"
    assert summary.as_dict()["events"] == 6


@pytest.mark.asyncio
async def test_no_pause_when_pause_is_zero(monkeypatch) -> None:
    async def fake_ingest(*_a, **_k):
        return [_result("succeeded", 0)]

    monkeypatch.setattr(si, "ingest_benzinga_category_for_range", fake_ingest)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    summary = await si.run_batches(
        batches=["A", "B"],
        from_date=date(2026, 3, 1),
        to_date=date(2026, 3, 31),
        client=object(),
        session_factory=_Session,
        pause_seconds=0.0,
        sleep=fake_sleep,
    )
    assert sleeps == []
    assert summary.failed_batches == []


# --- revisions through the real ingestion path (fake repository) -----------------


class _FakeRepo:
    def __init__(self) -> None:
        self.partitions: dict = {}
        self.revisions: dict = {}
        self.events: list[dict] = []

    async def list_succeeded_partitions_in_range(self, **_kwargs):
        return set()

    async def get_or_create_partition(
        self, *, source, category, market, partition_date
    ):
        return self.partitions.setdefault(
            (category, partition_date),
            SimpleNamespace(
                status="pending",
                event_count=0,
                error=None,
                partition_date=partition_date,
            ),
        )

    async def mark_partition_running(self, partition):
        partition.status = "running"

    async def mark_partition_succeeded(self, partition, *, event_count):
        partition.status = "succeeded"
        partition.event_count = event_count

    async def mark_partition_pending(self, partition):
        partition.status = "pending"

    async def mark_partition_failed(self, partition, *, error):
        partition.status = "failed"
        partition.error = error

    async def latest_revision(self, *, source, category, market, source_event_id):
        rows = self.revisions.get(source_event_id, [])
        return rows[-1] if rows else None

    async def append_revision(
        self, *, source_event_id, content_hash, observed_at, **_kw
    ):
        self.revisions.setdefault(source_event_id, []).append(
            SimpleNamespace(content_hash=content_hash, observed_at=observed_at)
        )
        return True

    async def upsert_event_with_values(
        self, event_data, values, *, replace_values=False
    ):
        self.events.append(
            {
                "event": dict(event_data),
                "values": list(values),
                "replace": replace_values,
            }
        )
        return SimpleNamespace(id=len(self.events))


class _Client:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def fetch(self, category, *, from_date, to_date, symbols=None):
        return self.rows


@pytest.mark.asyncio
async def test_same_settlement_payload_is_idempotent_and_a_change_is_a_revision() -> (
    None
):
    from app.services.benzinga_calendars.ingestion import (
        ingest_benzinga_category_for_range,
    )

    repo = _FakeRepo()
    window = (date(2026, 3, 24), date(2026, 3, 24))
    first = _rows("TSTA") + _rows("TSTB")

    await ingest_benzinga_category_for_range(
        None,
        "short_interest",
        *window,
        symbols="TSTA,TSTB",
        client=_Client(first),
        repo=repo,
        skip_succeeded=False,
        fetched_at=OBSERVED,
    )
    assert len(repo.events) == 2
    assert repo.events[0]["event"]["source_event_id"] == (
        "benzinga:short_interest:TSTA:2026-03-13"
    )

    # Same payload again: no new revision and no second upsert.
    await ingest_benzinga_category_for_range(
        None,
        "short_interest",
        *window,
        symbols="TSTA,TSTB",
        client=_Client(first),
        repo=repo,
        skip_succeeded=False,
        fetched_at=OBSERVED + timedelta(hours=1),
    )
    assert len(repo.events) == 2
    assert all(len(rows) == 1 for rows in repo.revisions.values())

    # A restated total is a new revision; the first observation is kept.
    restated = json.loads(json.dumps(first))
    restated[0]["totalShortInterest"] = "1100000"
    await ingest_benzinga_category_for_range(
        None,
        "short_interest",
        *window,
        symbols="TSTA",
        client=_Client(restated),
        repo=repo,
        skip_succeeded=False,
        fetched_at=OBSERVED + timedelta(days=1),
    )
    tsta_key = "benzinga:short_interest:TSTA:2026-03-13"
    assert len(repo.revisions[tsta_key]) == 2
    assert repo.revisions[tsta_key][0].observed_at == OBSERVED
    assert repo.events[-1]["replace"] is True
    assert repo.events[-1]["event"]["source_event_id"] == tsta_key


@pytest.mark.asyncio
async def test_symbol_filtered_batches_leave_partitions_pending() -> None:
    from app.services.benzinga_calendars.ingestion import (
        ingest_benzinga_category_for_range,
    )

    repo = _FakeRepo()
    results = await ingest_benzinga_category_for_range(
        None,
        "short_interest",
        date(2026, 3, 24),
        date(2026, 3, 24),
        symbols="TSTA",
        client=_Client(_rows()),
        repo=repo,
        skip_succeeded=False,
        fetched_at=OBSERVED,
    )
    assert [r.status for r in results] == ["pending"]


def test_date_only_publication_passes_the_repository_validator() -> None:
    from app.services.market_events.repository import _normalize_publication

    event = _normalize(_rows()[0]).event
    payload = {key: event[key] for key in ("published_date", "published_precision")}
    _normalize_publication(payload)
    assert payload["published_at"] is None
    assert payload["published_offset"] is None

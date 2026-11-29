"""hk 7360: record and label passes with the reads replaced by fakes (no DB)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.services.us_premarket_forward import reader, rules, service, writer

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 30)  # Monday, a regular XNYS session
NOW = datetime(2026, 11, 30, 13, 30, tzinfo=UTC)
PRE_DECISION = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)


class _Session:
    """Stands in for AsyncSession; the fake reads never touch it."""


def _momentum() -> list[reader.MomentumRow]:
    return [
        reader.MomentumRow(
            symbol="AAPL",
            snapshot_at=datetime(2026, 11, 30, 12, 55, tzinfo=UTC),
            rank=3,
            change_rate=Decimal("6.00"),
            source="alpaca_screener",
        ),
        reader.MomentumRow(
            symbol="MSFT",
            snapshot_at=datetime(2026, 11, 30, 12, 55, tzinfo=UTC),
            rank=9,
            change_rate=Decimal("3.00"),
            source="alpaca_screener",
        ),
    ]


def _event_facts() -> list[rules.EventFact]:
    return [
        rules.EventFact(
            provider=rules.EVENT_BENZINGA_EARNINGS,
            source_event_id="bz-aapl",
            symbol="AAPL",
            known_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
            first_received_at=datetime(2026, 11, 30, 12, 5, tzinfo=UTC),
            revised_after_decision=False,
        )
    ]


def _bars() -> dict[str, list[rules.Bar]]:
    return {
        "AAPL": [
            rules.Bar(
                symbol="AAPL",
                start=datetime(2026, 11, 30, 12, 59, tzinfo=UTC),
                venue="NASD",
                segment="US_PRE",
                close=Decimal("101"),
                retrieved_at=datetime(2026, 11, 30, 13, 0, tzinfo=UTC),
            )
        ]
    }


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def momentum_rows(session: Any, *, day: date, decision: datetime):
        return _momentum()

    async def screener_rows(session: Any, *, day: date, decision: datetime):
        return []

    async def event_facts(session: Any, *, symbols, day: date, decision: datetime):
        return _event_facts()

    async def entry_bars(session: Any, *, symbols, segment: str, decision: datetime):
        return _bars()

    monkeypatch.setattr(reader, "momentum_rows", momentum_rows)
    monkeypatch.setattr(reader, "screener_rows", screener_rows)
    monkeypatch.setattr(reader, "event_facts", event_facts)
    monkeypatch.setattr(reader, "entry_bars", entry_bars)


@pytest.mark.asyncio
async def test_plan_slot_records_each_candidate_and_arm(fakes: None) -> None:
    report, rows = await service.plan_slot(_Session(), day=DAY, slot="pre", now=NOW)

    assert report["status"] == "planned"
    assert report["candidates"] == 2
    assert report["entry_bars_found"] == 1
    assert report["arm_c"] == "not_recorded:arm_c_unconfigured"
    assert report["session_segment"] == "US_PRE"
    assert len(rows) == 4  # two candidates x arms A and B
    by_key = {(r["symbol"], r["arm"]): r for r in rows}
    assert by_key[("AAPL", "A")]["entered"] is True
    assert by_key[("AAPL", "B")]["entered"] is True
    assert by_key[("MSFT", "A")]["entered"] is False
    assert by_key[("MSFT", "B")]["entered"] is False


@pytest.mark.asyncio
async def test_entry_is_recorded_with_its_venue_and_price(fakes: None) -> None:
    _, rows = await service.plan_slot(_Session(), day=DAY, slot="pre", now=NOW)
    aapl = next(r for r in rows if r["symbol"] == "AAPL" and r["arm"] == "B")
    assert aapl["entry_venue"] == "NASD"
    assert aapl["entry_price"] == Decimal("101")
    assert aapl["entry_reason"] == rules.ENTRY_MEASURED
    assert aapl["entry_bar_at"] == datetime(2026, 11, 30, 12, 59, tzinfo=UTC)
    msft = next(r for r in rows if r["symbol"] == "MSFT" and r["arm"] == "B")
    assert msft["entry_price"] is None
    assert msft["entry_reason"] == rules.ENTRY_NO_BAR


@pytest.mark.asyncio
async def test_signal_identity_is_stable_across_plans(fakes: None) -> None:
    _, first = await service.plan_slot(_Session(), day=DAY, slot="pre", now=NOW)
    _, second = await service.plan_slot(_Session(), day=DAY, slot="pre", now=NOW)
    assert [r["signal_id"] for r in first] == [r["signal_id"] for r in second]
    assert len({r["signal_id"] for r in first}) == len(first)


@pytest.mark.asyncio
async def test_dry_run_never_calls_the_writer(
    fakes: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> int:
        raise AssertionError("dry run must not write")

    monkeypatch.setattr(writer, "insert_signals", boom)
    report = await service.record_slot(
        _Session(), day=DAY, slot="pre", now=NOW, commit=False
    )
    assert report["dry_run"] is True
    assert report["written"] == 0


@pytest.mark.asyncio
async def test_commit_writes_the_planned_rows(
    fakes: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    async def fake_insert(session: Any, rows: Any) -> int:
        seen.extend(rows)
        return len(rows)

    monkeypatch.setattr(writer, "insert_signals", fake_insert)
    report = await service.record_slot(
        _Session(), day=DAY, slot="pre", now=NOW, commit=True
    )
    assert report["dry_run"] is False
    assert report["written"] == 4
    assert len(seen) == 4


@pytest.mark.asyncio
async def test_a_decision_in_the_future_is_refused(fakes: None) -> None:
    early = PRE_DECISION - timedelta(minutes=1)
    report = await service.record_slot(
        _Session(), day=DAY, slot="pre", now=early, commit=True
    )
    assert report["status"] == "refused"
    assert report["reason"] == "decision_in_future"


@pytest.mark.asyncio
async def test_a_weekend_is_skipped_not_recorded(fakes: None) -> None:
    report = await service.record_slot(
        _Session(), day=date(2026, 11, 28), slot="pre", now=NOW, commit=True
    )
    assert report["status"] == "skipped"
    assert report["reason"] == "not_trading_session"


@pytest.mark.asyncio
async def test_unknown_slot_is_a_programmer_error(fakes: None) -> None:
    with pytest.raises(ValueError):
        await service.plan_slot(_Session(), day=DAY, slot="noon", now=NOW)


@pytest.mark.asyncio
async def test_labels_wait_for_the_grace_then_judge_each_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signal_id = rules.signal_id(decision=PRE_DECISION, symbol="AAPL", arm="B")

    async def recorded(session: Any, *, day: date, version: str):
        return [
            reader.RecordedSignal(
                signal_id=signal_id,
                decision_at=PRE_DECISION,
                session_segment="US_PRE",
                symbol="AAPL",
                entry_venue="NASD",
                entry_bar_at=datetime(2026, 11, 30, 12, 59, tzinfo=UTC),
                entry_price=Decimal("101"),
            )
        ]

    async def labeled(session: Any, *, day: date, version: str):
        return set()

    async def label_bars(session: Any, *, symbols, segment, start, end):
        return {
            "AAPL": [
                rules.Bar(
                    symbol="AAPL",
                    start=PRE_DECISION + timedelta(minutes=4),
                    venue="NASD",
                    segment="US_PRE",
                    close=Decimal("103"),
                    retrieved_at=PRE_DECISION + timedelta(minutes=5),
                )
            ]
        }

    monkeypatch.setattr(reader, "recorded_signals", recorded)
    monkeypatch.setattr(reader, "labeled_horizons", labeled)
    monkeypatch.setattr(reader, "label_bars", label_bars)

    # 13:30 UTC: the 5m horizon (13:05) has passed its grace (13:20); the rest wait.
    rows, summary = await service.plan_labels(_Session(), day=DAY, now=NOW)
    assert summary["labels_due"] == 1
    assert summary["labels_pending"] == 3
    (row,) = rows
    assert row["horizon"] == "5m"
    assert row["status"] == "measured"
    assert row["return_rate"] == Decimal("103") / Decimal("101") - 1

    # 16:00 UTC is after every grace: 120m crosses the pre-market end and is unmeasured.
    late = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
    rows_late, _ = await service.plan_labels(_Session(), day=DAY, now=late)
    crossing = [r for r in rows_late if r["horizon"] == "120m"]
    assert crossing and crossing[0]["reason"] == "window_crosses_session_end"
    assert crossing[0]["return_rate"] is None

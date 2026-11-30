"""hk 7360: regression tests for the mergewake findings on PR #2768 (head f5dd335)."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.services.us_premarket_forward import reader, rules, service

pytestmark = pytest.mark.unit

PACKAGE = (
    Path(__file__).resolve().parents[3] / "app" / "services" / "us_premarket_forward"
)


class _Session:
    """Stands in for AsyncSession; the fake reads never touch it."""


# ---- finding 1 (high): the deployed image does not ship research/ ----------


def test_package_never_imports_the_research_tree() -> None:
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert name.split(".")[0] != "research", f"{path.name} imports {name}"


@pytest.mark.parametrize(
    ("event_date", "raw_time"),
    [
        (date(2026, 11, 30), "16:00:00"),
        (date(2026, 11, 30), "bmo"),
        (date(2026, 11, 30), "amc"),
        (date(2026, 11, 30), "dmh"),
        (date(2026, 11, 30), "07:30"),
        (date(2026, 11, 30), ""),
        (date(2026, 11, 30), None),
        (date(2026, 11, 30), "garbage"),
        (date(2026, 7, 6), "16:00:00"),
    ],
)
def test_vendored_benzinga_mapping_matches_the_hk_7300_mapping(
    event_date: date, raw_time: object
) -> None:
    from research.us_earnings_gap.events import benzinga_known_at

    expected_at, expected_reason = benzinga_known_at(event_date, raw_time)
    got_at = rules.benzinga_release_instant(event_date, raw_time)
    assert got_at == expected_at


# ---- finding 2 (high): post-slot window is today's regular close ------------


@pytest.mark.asyncio
async def test_post_slot_window_starts_at_todays_regular_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Released at 15:00 ET today, during the regular session. By the 16:05 ET post
    # decision the window (today's 16:00 close, decision] has already started, so
    # the release is before the window and must not count for arm B.
    released_intraday = datetime(2026, 11, 30, 20, 0, tzinfo=UTC)  # 15:00 ET

    async def momentum_rows(session: Any, *, day: date, decision: datetime):
        return [
            reader.MomentumRow(
                symbol="AAPL",
                snapshot_at=datetime(2026, 11, 30, 21, 0, tzinfo=UTC),
                rank=1,
                change_rate=Decimal("6.00"),
                source="alpaca_screener",
            )
        ]

    async def screener_rows(session: Any, *, day: date, decision: datetime):
        return []

    async def event_facts(session: Any, *, symbols, day: date, decision: datetime):
        return [
            rules.EventFact(
                provider=rules.EVENT_BENZINGA_EARNINGS,
                source_event_id="bz-aapl",
                symbol="AAPL",
                known_at=released_intraday,
                first_received_at=released_intraday + timedelta(minutes=1),
                revised_after_decision=False,
            )
        ]

    async def entry_bars(session: Any, *, symbols, segment: str, decision: datetime):
        return {}

    monkeypatch.setattr(reader, "momentum_rows", momentum_rows)
    monkeypatch.setattr(reader, "screener_rows", screener_rows)
    monkeypatch.setattr(reader, "event_facts", event_facts)
    monkeypatch.setattr(reader, "entry_bars", entry_bars)

    report, rows = await service.plan_slot(
        _Session(),
        day=date(2026, 11, 30),
        slot="post",
        now=datetime(2026, 11, 30, 22, 0, tzinfo=UTC),
    )
    assert report["status"] == "planned"
    b_row = next(r for r in rows if r["arm"] == "B")
    assert b_row["entered"] is False
    assert b_row["decision_reason"] == rules.REASON_NO_USABLE_EVENT
    assert report["event_exclusions"] == {"released_before_window": 1}


def test_regular_and_pre_slots_still_use_the_previous_close() -> None:
    previous_close = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    today_close = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
    pre = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    regular = datetime(2026, 11, 30, 14, 35, tzinfo=UTC)
    assert (
        rules.window_start_for(
            decision=pre, previous_close=previous_close, today_close=today_close
        )
        == previous_close
    )
    assert (
        rules.window_start_for(
            decision=regular, previous_close=previous_close, today_close=today_close
        )
        == previous_close
    )
    post = datetime(2026, 11, 30, 21, 5, tzinfo=UTC)
    assert (
        rules.window_start_for(
            decision=post, previous_close=previous_close, today_close=today_close
        )
        == today_close
    )


# ---- finding 3 (low): deterministic latest-score choice ---------------------


def test_score_choice_does_not_depend_on_row_order() -> None:
    same = datetime(2026, 11, 30, 12, 55, tzinfo=UTC)
    first = reader.MomentumRow(
        symbol="AAPL",
        snapshot_at=same,
        rank=2,
        change_rate=Decimal("4.00"),
        source="kis_overseas_ranking",
    )
    second = reader.MomentumRow(
        symbol="AAPL",
        snapshot_at=same,
        rank=2,
        change_rate=Decimal("7.00"),
        source="alpaca_screener",
    )
    forward = service._score_for("AAPL", [first, second], [])
    backward = service._score_for("AAPL", [second, first], [])
    assert forward == backward


# ---- finding 4 (low): a non-positive bar cannot become the entry ------------


def test_zero_close_bar_is_never_the_entry() -> None:
    decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    good = rules.Bar(
        symbol="AAPL",
        start=decision - timedelta(minutes=2),
        venue="NASD",
        segment="US_PRE",
        close=Decimal("101"),
        retrieved_at=decision - timedelta(minutes=1),
    )
    bad = rules.Bar(
        symbol="AAPL",
        start=decision - timedelta(minutes=1),
        venue="NASD",
        segment="US_PRE",
        close=Decimal("0"),
        retrieved_at=decision,
    )
    entry = rules.select_entry_bar([good, bad], decision=decision, segment="US_PRE")
    assert entry is not None
    assert entry.close == Decimal("101")


def test_zero_close_alone_yields_no_entry() -> None:
    decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    bad = rules.Bar(
        symbol="AAPL",
        start=decision - timedelta(minutes=1),
        venue="NASD",
        segment="US_PRE",
        close=Decimal("-3"),
        retrieved_at=decision - timedelta(seconds=30),
    )
    assert rules.select_entry_bar([bad], decision=decision, segment="US_PRE") is None


# ---- finding 5 (low): a non-session day is skipped, not refused -------------


@pytest.mark.asyncio
async def test_labels_on_a_holiday_are_skipped_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def recorded(session: Any, *, day: date, version: str):
        return []

    async def labeled(session: Any, *, day: date, version: str):
        return set()

    monkeypatch.setattr(reader, "recorded_signals", recorded)
    monkeypatch.setattr(reader, "labeled_horizons", labeled)
    # Saturday: no session, so no signals can exist.
    rows, summary = await service.plan_labels(
        _Session(), day=date(2026, 11, 28), now=datetime(2026, 11, 29, 2, 0, tzinfo=UTC)
    )
    assert rows == []
    assert summary["status"] == "skipped"
    assert summary["reason"] == "not_trading_session"


# ---- major (mergewake, PR #2768 head 30c0bb4): a zero exit close is unmeasured -----


def test_zero_exit_close_is_unmeasured_not_a_measured_label() -> None:
    decision = datetime(2026, 11, 30, 14, 35, tzinfo=UTC)
    segment_end_at = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
    entry = rules.EntryBar(
        venue="NASD", start=decision - timedelta(minutes=1), close=Decimal("100")
    )
    zero_exit = rules.Bar(
        symbol="AAPL",
        start=decision + timedelta(minutes=4),
        venue="NASD",
        segment="US_REGULAR",
        close=Decimal("0"),
        retrieved_at=decision + timedelta(minutes=5),
    )
    label = rules.compute_label(
        bars=[zero_exit],
        entry=entry,
        segment="US_REGULAR",
        decision=decision,
        horizon="5m",
        segment_end_at=segment_end_at,
    )
    assert label.status == "unmeasured"
    assert label.reason == "exit_price_zero"
    assert label.exit_price is None and label.return_rate is None


# ---- PR #2779 mergewake findings (head 78ba754) ---------------------------------


def _signal_row_for_labels(decision: datetime) -> reader.RecordedSignal:
    return reader.RecordedSignal(
        signal_id=rules.signal_id(decision=decision, symbol="AAPL", arm="B"),
        decision_at=decision,
        session_segment="US_PRE",
        symbol="AAPL",
        entry_venue="NASD",
        entry_bar_at=decision - timedelta(minutes=1),
        entry_price=Decimal("101"),
    )


@pytest.mark.asyncio
async def test_missing_exit_bar_stays_pending_until_the_final_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Coverage reasons are never frozen on the first look: a collector outage must
    # be able to recover, so an absent exit bar waits LABEL_FINAL_AFTER.
    decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)

    async def recorded(session: Any, *, day: date, version: str):
        return [_signal_row_for_labels(decision)]

    async def labeled(session: Any, *, day: date, version: str):
        return set()

    async def label_bars(session: Any, *, symbols, segment, start, end):
        return {}  # no exit bar at all

    monkeypatch.setattr(reader, "recorded_signals", recorded)
    monkeypatch.setattr(reader, "labeled_horizons", labeled)
    monkeypatch.setattr(reader, "label_bars", label_bars)

    early = datetime(2026, 11, 30, 13, 20, tzinfo=UTC)  # 5m grace has passed
    rows_early, summary_early = await service.plan_labels(
        _Session(), day=date(2026, 11, 30), now=early
    )
    assert not [r for r in rows_early if r["horizon"] == "5m"]
    assert summary_early["labels_pending"] >= 1

    final = (
        decision + timedelta(minutes=5) + rules.LABEL_FINAL_AFTER + timedelta(hours=1)
    )
    rows_final, _ = await service.plan_labels(
        _Session(), day=date(2026, 11, 30), now=final
    )
    five = [r for r in rows_final if r["horizon"] == "5m"]
    assert five and five[0]["status"] == "unmeasured"
    assert five[0]["reason"] == "exit_bar_missing"


def test_rule_hash_covers_every_recorder_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = rules._rule_payload()
    changes = {
        "BENZINGA_BMO_KNOWN_AT": time(7, 30),
        "BENZINGA_AMC_KNOWN_AT": time(16, 30),
        "EVENT_LOOKBACK_DAYS": 8,
        "SEC_FORMS": ("8-K",),
        "SEC_ITEM_2_02": "2.03",
        "SETTLE_LAG": timedelta(minutes=30),
    }
    for name, value in changes.items():
        monkeypatch.setattr(rules, name, value)
        assert rules._rule_payload() != baseline, f"{name} is not pinned by RULE_SHA256"
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_record_refuses_before_inputs_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)

    async def momentum_rows(session: Any, *, day: date, decision: datetime):
        return [
            reader.MomentumRow(
                symbol="AAPL",
                snapshot_at=decision - timedelta(minutes=5),
                rank=1,
                change_rate=Decimal("6.00"),
                source="alpaca_screener",
            )
        ]

    async def screener_rows(session: Any, *, day: date, decision: datetime):
        return []

    async def event_facts(session: Any, *, symbols, day: date, decision: datetime):
        return []

    async def entry_bars(session: Any, *, symbols, segment: str, decision: datetime):
        return {}

    monkeypatch.setattr(reader, "momentum_rows", momentum_rows)
    monkeypatch.setattr(reader, "screener_rows", screener_rows)
    monkeypatch.setattr(reader, "event_facts", event_facts)
    monkeypatch.setattr(reader, "entry_bars", entry_bars)

    report, rows = await service.plan_slot(
        _Session(),
        day=date(2026, 11, 30),
        slot="pre",
        now=decision + timedelta(minutes=5),
    )
    assert report["status"] == "refused"
    assert report["reason"] == "inputs_not_settled"
    assert rows == []


def test_label_cli_covers_the_recent_window() -> None:
    from scripts import us_premarket_forward as cli

    default = cli._parse_args(["label", "--date", "2026-11-30"])
    assert default.days_back == 1
    widened = cli._parse_args(["label", "--date", "2026-11-30", "--days-back", "5"])
    assert widened.days_back == 5

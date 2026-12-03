"""KR swing pipeline tests with a fake session (no database). hk 8231."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.timezone import KST
from app.services.kr_swing import pipeline, rules
from app.services.market_events.session_calendar import next_trading_session

DAY = date(2026, 4, 14)  # a KRX session with no holiday in the calendar
RECEIVED = datetime(2026, 4, 15, 8, 30, tzinfo=KST).astimezone(UTC)


def _kst(day: date, hour: int = 0) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=KST)


def _weekday_series(
    symbol: str, *, rising: bool, value: str = "5000000000"
) -> list[SimpleNamespace]:
    """Weekday bars. Each is ingested the next morning, so it is settled."""
    rows: list[SimpleNamespace] = []
    day = date(2025, 1, 1)
    index = 0
    while day <= DAY:
        if day.weekday() < 5:
            close = str(100 + index) if rising else "100"
            rows.append(
                SimpleNamespace(
                    symbol=symbol,
                    time=_kst(day),
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    value=value,
                    first_received_at=RECEIVED,
                    ingested_at=_kst(day + timedelta(days=1), 8),
                )
            )
            index += 1
        day += timedelta(days=1)
    return rows


class _Rows:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _FakeSession:
    """Answers the planning queries by the table each one names."""

    def __init__(
        self,
        universe,
        bars,
        official,
        markets=None,
        market_completions=(),
        market_completions_after_official_read=None,
    ) -> None:
        self._universe = universe
        self._bars = bars
        self._official = official
        self._markets = markets or {}
        self._market_completions = market_completions
        self._market_completions_after_official_read = (
            market_completions_after_official_read
        )

    async def execute(self, statement, params=None):
        text = str(statement)
        if "kr_symbol_universe" in text:
            return _Rows(
                [
                    SimpleNamespace(
                        symbol=s,
                        exchange=self._markets.get(s, "KOSPI"),
                        krx_trading_suspended=None,
                        delist_date=None,
                    )
                    for s in self._universe
                ]
            )
        if "krx_official_daily_market_completions" in text:
            complete_markets = self._clean_markets(self._market_completions, text)
            if "LEFT JOIN public.krx_official_daily" not in text:
                return _Rows(
                    [SimpleNamespace(market=market) for market in complete_markets]
                )
            rows = [
                SimpleNamespace(
                    symbol=row.symbol,
                    market=row.market,
                    close_price=row.close_price,
                    first_received_at=row.first_received_at,
                    full_day_zero_volume=row.full_day_zero_volume,
                    complete_markets=complete_markets,
                )
                for row in self._official
            ]
            if not rows:
                rows = [
                    SimpleNamespace(
                        symbol=None,
                        market=None,
                        close_price=None,
                        first_received_at=None,
                        full_day_zero_volume=None,
                        complete_markets=complete_markets,
                    )
                ]
            if self._market_completions_after_official_read is not None:
                self._market_completions = self._market_completions_after_official_read
            return _Rows(rows)
        if "krx_official_daily" in text:
            if self._market_completions_after_official_read is not None:
                self._market_completions = self._market_completions_after_official_read
            return _Rows(self._official)
        if "kr_candles_1d" in text:
            return _Rows(self._bars)
        raise AssertionError(f"unexpected statement: {text[:60]}")

    @staticmethod
    def _clean_markets(market_completions, statement: str) -> list[str]:
        if "rejected_count = 0" in statement:
            market_completions = [
                (market, rejected_count)
                for market, rejected_count in market_completions
                if rejected_count == 0
            ]
        return [market for market, _ in market_completions]


def _bars_for(symbols_rising: dict[str, bool]) -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    for symbol, rising in symbols_rising.items():
        rows.extend(_weekday_series(symbol, rising=rising))
    return rows


@pytest.mark.asyncio
async def test_plan_records_groups_control_and_display_flag() -> None:
    session = _FakeSession(
        universe=["000001", "000002", "267260"],
        bars=_bars_for({"000001": True, "000002": False, "267260": True}),
        official=[_official_row("000001", "kospi", close_price="999")],
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    by_key = {(r.symbol, r.grp): r for r in plan.records}
    assert ("000001", "A") in by_key
    assert ("267260", "A") in by_key
    assert by_key[("267260", "A")].display_only is True
    assert by_key[("000001", "A")].display_only is False
    # Control is matched to the performance group A (one name, 000001), and
    # the display-only name never enters the pool.
    controls = [r.symbol for r in plan.records if r.grp == "C"]
    assert controls == ["000002"]
    official_row = by_key[("000001", "A")]
    assert official_row.capture_source == "krx_official_daily"
    assert official_row.close == Decimal("999")
    assert by_key[("000002", "C")].capture_source == "kr_candles_1d"


@pytest.mark.asyncio
async def test_first_enterable_is_next_regular_open_in_kst() -> None:
    session = _FakeSession(
        universe=["000001"],
        bars=_bars_for({"000001": True}),
        official=[],
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    nxt = next_trading_session("kr", DAY)
    assert nxt is not None
    expected = datetime.combine(nxt, rules.REGULAR_OPEN, tzinfo=KST)
    assert plan.records
    assert all(r.first_enterable_at == expected for r in plan.records)


@pytest.mark.asyncio
async def test_same_day_ingested_bar_is_never_used() -> None:
    """A row written on its own session day (hk 7647 after-hours) is never settled.

    With the signal day unsettled, no settled bars cover the session, so the
    session is refused as incomplete rather than planned from provisional data.
    """
    rows = _bars_for({"000001": True})
    for row in rows:
        if row.time == _kst(DAY):
            row.ingested_at = _kst(DAY, 20)
    session = _FakeSession(universe=["000001"], bars=rows, official=[])
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert refused.value.code == "collection_incomplete"


@pytest.mark.asyncio
async def test_unsettled_session_is_refused_and_writes_nothing() -> None:
    session = _FakeSession(
        universe=["000001"], bars=_bars_for({"000001": True}), official=[]
    )
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY)
    assert refused.value.code == "session_not_settled"


@pytest.mark.asyncio
async def test_non_session_date_is_refused() -> None:
    session = _FakeSession(universe=[], bars=[], official=[])
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(
            session, date(2026, 4, 11), run_day=date(2026, 4, 20)
        )
    assert refused.value.code == "not_a_session"


def _item(day: date, *, settled: bool = True) -> pipeline._Loaded:
    value = Decimal("100")
    bar = rules.Bar(
        session=day,
        open=value,
        high=value,
        low=value,
        close=value,
        value=Decimal("5000000000"),
    )
    ingested = _kst(day + timedelta(days=1), 8) if settled else _kst(day, 20)
    received = _kst(day + timedelta(days=1), 8)
    return pipeline._Loaded(day, bar, received, ingested)


def test_legacy_bar_written_after_session_is_settled() -> None:
    item = _item(DAY)
    item = pipeline._Loaded(
        item.session, item.bar, None, _kst(DAY + timedelta(days=1), 8)
    )

    assert item.settled is True


def test_legacy_bar_written_on_session_day_is_unsettled() -> None:
    item = _item(DAY)
    item = pipeline._Loaded(item.session, item.bar, None, _kst(DAY, 20))

    assert item.settled is False


def test_bar_with_same_day_receipt_and_later_write_is_settled() -> None:
    item = _item(DAY)
    item = pipeline._Loaded(
        item.session, item.bar, _kst(DAY, 20), _kst(DAY + timedelta(days=1), 8)
    )

    assert item.settled is True


@pytest.mark.asyncio
async def test_bars_settled_by_later_write_are_counted_in_evaluation_window() -> None:
    rows = _bars_for({"000001": True})
    for row in rows:
        row.first_received_at = row.time
    session = _FakeSession(universe=["000001"], bars=rows, official=[])

    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert plan.counts["settled_by_later_write"] == rules.BREAKOUT_LOOKBACK + 1
    assert any(row.symbol == "000001" and row.grp == "A" for row in plan.records)


def test_forward_items_stop_at_run_date_and_at_a_gap_or_provisional_bar() -> None:
    series = []
    day = DAY
    for _ in range(40):
        day = next_trading_session("kr", day)
        assert day is not None
        series.append(_item(day))
    run_day = series[9].session
    assert len(pipeline._forward_items(series, DAY, run_day)) == 9

    gapped = [item for item in series if item.session != series[2].session]
    assert len(pipeline._forward_items(gapped, DAY, date(2026, 12, 31))) == 2

    provisional = list(series)
    provisional[2] = _item(series[2].session, settled=False)
    assert len(pipeline._forward_items(provisional, DAY, date(2026, 12, 31))) == 2


def test_commit_refuses_anything_but_the_current_forward_session() -> None:
    from scripts.kr_swing_record import commit_refusal, label_refusal

    run = date(2026, 12, 7)
    previous = date(2026, 12, 4)
    assert commit_refusal(previous, run, previous) is None
    assert (
        commit_refusal(date(2026, 12, 3), run, previous)
        == "not_current_forward_session"
    )
    assert commit_refusal(previous, run, None) == "calendar_unknown"
    assert (
        commit_refusal(date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 3))
        == "before_forward_start"
    )
    assert label_refusal(date(2026, 12, 8), run) == "run_date_in_future"
    assert label_refusal(run, run) is None


@pytest.mark.asyncio
async def test_candle_capture_is_the_later_of_first_receipt_and_last_write() -> None:
    """A revised candle keeps its first receipt; the close used is the later write."""
    rows = _bars_for({"000001": True})
    for row in rows:
        if row.time == _kst(DAY):
            row.ingested_at = _kst(DAY + timedelta(days=2), 9)
    session = _FakeSession(universe=["000001"], bars=rows, official=[])
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=3))
    (record,) = [r for r in plan.records if r.grp == "A"]
    assert record.capture_time == datetime.combine(
        DAY + timedelta(days=2), time(9), tzinfo=KST
    )


@pytest.mark.asyncio
async def test_lookback_revision_after_entry_open_delays_signal_capture() -> None:
    rows = _bars_for({"000001": True})
    required = pipeline._trailing_sessions(DAY, rules.BREAKOUT_LOOKBACK + 1)
    lookback = min(
        (row for row in rows if row.time.date() in required), key=lambda row: row.time
    )
    lookback.ingested_at = _kst(DAY + timedelta(days=1), 9).replace(minute=15)
    session = _FakeSession(universe=["000001"], bars=rows, official=[])

    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=2))

    (record,) = [row for row in plan.records if row.grp == "A"]
    entry_session = next_trading_session("kr", DAY)
    assert entry_session is not None
    assert record.capture_time == _kst(DAY + timedelta(days=1), 9).replace(minute=15)
    assert pipeline.next_open_is_enterable(record.capture_time, entry_session) is False


@pytest.mark.asyncio
async def test_missing_session_in_the_window_skips_the_symbol() -> None:
    """A gap inside the 200-session window is incomplete history, not a breakout."""
    previous = pipeline._trailing_sessions(DAY, 2)
    gap_day = sorted(previous)[0]
    rows = [
        row
        for row in _weekday_series("000001", rising=True)
        if row.time != _kst(gap_day)
    ]
    session = _FakeSession(universe=["000001"], bars=rows, official=[])
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert plan.records == ()
    assert plan.counts["incomplete_history"] == 1


@pytest.mark.asyncio
async def test_incomplete_collection_refuses_the_session() -> None:
    """Commit must not freeze a cohort while the session's bars are still arriving."""
    session = _FakeSession(
        universe=["000001", "000002"],
        bars=_bars_for({"000001": True}),
        official=[],
    )
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert refused.value.code == "collection_incomplete"


class _MetaSession(_FakeSession):
    """Same as _FakeSession, with a per-symbol halt flag or delisting date."""

    def __init__(self, universe, bars, official, meta, markets=None) -> None:
        super().__init__(universe, bars, official, markets=markets)
        self._meta = meta

    async def execute(self, statement, params=None):
        text = str(statement)
        if "kr_symbol_universe" in text:
            return _Rows(
                [
                    SimpleNamespace(
                        symbol=s,
                        exchange=self._markets.get(s, "KOSPI"),
                        krx_trading_suspended=self._meta.get(s, (None, None))[0],
                        delist_date=self._meta.get(s, (None, None))[1],
                    )
                    for s in self._universe
                ]
            )
        return await super().execute(statement, params)


@pytest.mark.asyncio
async def test_pre_collection_refusal_then_success_on_retry() -> None:
    """A session refused before collection finishes records normally once it does."""
    early = _FakeSession(
        universe=["000001", "000002"], bars=_bars_for({"000001": True}), official=[]
    )
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(early, DAY, run_day=DAY + timedelta(days=1))
    assert refused.value.code == "collection_incomplete"
    complete = _FakeSession(
        universe=["000001", "000002"],
        bars=_bars_for({"000001": True, "000002": False}),
        official=[],
    )
    plan = await pipeline.plan_session(complete, DAY, run_day=DAY + timedelta(days=1))
    assert any(r.symbol == "000001" and r.grp == "A" for r in plan.records)


@pytest.mark.asyncio
async def test_genuine_empty_cohort_is_a_complete_session() -> None:
    """Every symbol settled and nothing breaks out: a valid empty cohort, not a refusal."""
    session = _FakeSession(
        universe=["000001", "000002"],
        bars=_bars_for({"000001": False, "000002": False}),
        official=[],
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert plan.records == ()
    assert plan.counts["documented_no_bar"] == 0


@pytest.mark.asyncio
async def test_halted_or_delisted_symbol_without_a_bar_is_documented() -> None:
    session = _MetaSession(
        universe=["000001", "000002"],
        bars=_bars_for({"000001": True}),
        official=[],
        meta={"000002": (True, None)},
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert plan.counts["documented_no_bar"] == 1
    assert any(r.symbol == "000001" for r in plan.records)


def _official_row(
    symbol: str,
    market: str,
    *,
    zero_volume: bool = False,
    close_price: str = "100",
    first_received_at: datetime = RECEIVED,
):
    return SimpleNamespace(
        symbol=symbol,
        market=market,
        close_price=close_price if not zero_volume else None,
        first_received_at=first_received_at,
        full_day_zero_volume=zero_volume,
    )


@pytest.mark.asyncio
async def test_complete_official_lists_document_symbol_absent_from_daily_rows() -> None:
    session = _FakeSession(
        universe=["000001", "0231Y0"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi", close_price="999"),
            _official_row("900001", "kosdaq"),
        ],
        markets={"0231Y0": "KOSPI"},
        market_completions=(("kospi", 0), ("kosdaq", 0)),
    )

    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert plan.counts["documented_no_bar_official_absent"] == 1
    assert plan.counts["documented_no_bar_official_zero_volume"] == 0
    assert plan.counts["official_kospi_rows"] == 1
    assert plan.counts["official_kosdaq_rows"] == 1
    assert any(record.symbol == "000001" for record in plan.records)


@pytest.mark.asyncio
async def test_complete_official_lists_document_full_day_zero_volume_row() -> None:
    session = _FakeSession(
        universe=["000001", "474930"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi"),
            _official_row("474930", "kosdaq", zero_volume=True),
        ],
        markets={"474930": "KOSDAQ"},
        market_completions=(("kospi", 0), ("kosdaq", 0)),
    )

    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert plan.counts["documented_no_bar_official_absent"] == 0
    assert plan.counts["documented_no_bar_official_zero_volume"] == 1
    assert plan.counts["documented_no_bar"] == 1


@pytest.mark.asyncio
async def test_same_day_zero_volume_row_does_not_document_gap() -> None:
    session = _FakeSession(
        universe=["000001", "474930"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi"),
            _official_row(
                "474930", "kosdaq", zero_volume=True, first_received_at=_kst(DAY, 15)
            ),
        ],
        markets={"474930": "KOSDAQ"},
        market_completions=(("kospi", 0), ("kosdaq", 0)),
    )

    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert refused.value.code == "collection_incomplete"


@pytest.mark.asyncio
async def test_zero_volume_row_from_other_market_does_not_document_gap() -> None:
    session = _FakeSession(
        universe=["000001", "474930"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi"),
            _official_row("474930", "kospi", zero_volume=True),
            _official_row("900001", "kosdaq"),
        ],
        markets={"474930": "KOSDAQ"},
        market_completions=(("kospi", 0), ("kosdaq", 0)),
    )

    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert refused.value.code == "collection_incomplete"


@pytest.mark.asyncio
async def test_official_list_missing_for_either_market_still_refuses_gap() -> None:
    session = _FakeSession(
        universe=["000001", "0231Y0"],
        bars=_bars_for({"000001": True}),
        official=[_official_row("000001", "kospi")],
        markets={"0231Y0": "KOSPI"},
    )

    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert refused.value.code == "collection_incomplete"


@pytest.mark.asyncio
async def test_rows_from_partial_collection_do_not_prove_list_completeness() -> None:
    """Stored rows alone cannot prove a partially rejected market was complete."""
    session = _FakeSession(
        universe=["000001", "0231Y0"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi"),
            _official_row("900001", "kosdaq"),
        ],
        markets={"0231Y0": "KOSPI"},
        # KOSPI stored a partial parse with one rejected member; KOSDAQ was clean.
        market_completions=(("kospi", 1), ("kosdaq", 0)),
    )

    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert refused.value.code == "collection_incomplete"


@pytest.mark.asyncio
async def test_official_rows_and_markers_use_one_snapshot() -> None:
    session = _FakeSession(
        universe=["000001", "0231Y0"],
        bars=_bars_for({"000001": True}),
        official=[
            _official_row("000001", "kospi"),
            _official_row("900001", "kosdaq"),
        ],
        markets={"0231Y0": "KOSPI"},
        market_completions=(("kospi", 1), ("kosdaq", 0)),
        # Simulate a clean collector commit after the planner's evidence read.
        market_completions_after_official_read=(("kospi", 0), ("kosdaq", 0)),
    )

    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    assert refused.value.code == "collection_incomplete"


def test_cli_refuses_future_dates_before_any_database_access(capsys) -> None:
    from scripts.kr_swing_record import main

    assert main(["label", "--run-date", "2099-01-01", "--commit"]) == 2
    assert "run_date_in_future" in capsys.readouterr().out
    assert main(["record", "--date", "2099-01-01", "--commit"]) == 2
    assert "not_current_forward_session" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_same_day_row_outside_the_window_does_not_drop_the_symbol() -> None:
    """Only the 201-session window decides a symbol; an old same-day row is ignored."""
    rows = _bars_for({"000001": True})
    oldest = min(rows, key=lambda row: row.time)
    oldest.ingested_at = _kst(oldest.time.date(), 20)
    session = _FakeSession(universe=["000001"], bars=rows, official=[])
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    assert any(r.symbol == "000001" and r.grp == "A" for r in plan.records)
    assert plan.counts["unsettled_bar"] == 0


def test_capture_after_the_entry_open_is_not_enterable() -> None:
    """A close learned after the next open cannot price a next-open entry."""
    entry = date(2026, 4, 15)
    before = datetime(2026, 4, 15, 8, 30, tzinfo=KST)
    after = datetime(2026, 4, 15, 9, 30, tzinfo=KST)
    assert pipeline.next_open_is_enterable(before, entry) is True
    assert pipeline.next_open_is_enterable(after, entry) is False

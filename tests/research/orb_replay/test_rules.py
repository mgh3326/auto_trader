"""ORB rule engine on synthetic 1-minute bars (no network, no database)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from research.orb_replay.prefix import opening_range_signal
from research.orb_replay.rules import (
    ET,
    INCOMPLETE_DUPLICATE,
    INCOMPLETE_INVALID_PRICE,
    INCOMPLETE_MISSING,
    Bar,
    DayOutcome,
    Trade,
    evaluate_day,
    replay_symbol,
    summarize,
)

DAY = date(2026, 6, 1)  # a Monday, full session


def _label(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _bar(day: date, minute: int, *, o: str, h: str, low: str, c: str) -> Bar:
    return Bar(
        start=datetime(
            day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=ET
        ),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(low),
        close=Decimal(c),
    )


def make_day(
    day: date = DAY,
    *,
    closes: dict[str, str] | None = None,
    opens: dict[str, str] | None = None,
    skip: tuple[str, ...] = (),
    extra: tuple[Bar, ...] = (),
) -> list[Bar]:
    """09:30-10:00 bars. The opening range is high 100, so H = 100.

    Minutes from 09:35 on default to close 99 (not above H), so a signal needs an
    explicit override in ``closes``. ``opens`` overrides the open for entry and exit
    prices. ``skip`` drops labelled minutes. ``extra`` appends arbitrary bars.
    """
    closes = closes or {}
    opens = opens or {}
    bars: list[Bar] = []
    for minute in range(9 * 60 + 30, 10 * 60 + 1):
        label = _label(minute)
        if label in skip:
            continue
        if minute < 9 * 60 + 35:
            high, low, close = "100", "98", "99"
        else:
            close = closes.get(label, "99")
            high, low = (
                str(Decimal(close) + Decimal("0.5")),
                str(Decimal(close) - Decimal("0.5")),
            )
        bars.append(
            _bar(day, minute, o=opens.get(label, "99"), h=high, low=low, c=close)
        )
    bars.extend(extra)
    return bars


def _trade(day: DayOutcome) -> Trade:
    assert day.trade is not None, f"expected a trade, got {day.status}"
    return day.trade


def test_one_bar_signal_enters_next_open_and_exits_at_ten_open() -> None:
    bars = make_day(closes={"09:40": "101"}, opens={"09:41": "100", "10:00": "101"})

    outcome = evaluate_day(DAY, bars)

    trade = _trade(outcome[1])
    assert trade.signal_time == "09:40"
    assert trade.entry_time == "09:41"
    assert trade.entry_price == Decimal("100")
    assert trade.exit_time == "10:00"
    assert trade.exit_price == Decimal("101")
    assert trade.gross_bp == Decimal("100")
    assert outcome[1].opening_high == Decimal("100")


def test_one_bar_signal_is_not_a_two_bar_signal() -> None:
    bars = make_day(closes={"09:40": "101"})

    outcome = evaluate_day(DAY, bars)

    assert outcome[1].status == "trade"
    assert outcome[2].status == "no_trade"


def test_two_bar_signal_fires_on_the_second_consecutive_close() -> None:
    bars = make_day(closes={"09:40": "101", "09:41": "102"})

    outcome = evaluate_day(DAY, bars)

    assert _trade(outcome[2]).signal_time == "09:41"
    assert _trade(outcome[2]).entry_time == "09:42"
    assert _trade(outcome[1]).signal_time == "09:40"


def test_close_at_h_resets_the_run() -> None:
    # 100 == H is not strictly above H, so the second run starts over.
    bars = make_day(closes={"09:40": "101", "09:41": "100", "09:42": "101"})

    outcome = evaluate_day(DAY, bars)

    assert outcome[2].status == "no_trade"
    assert _trade(outcome[1]).signal_time == "09:40"


def test_two_bars_after_a_reset_form_a_fresh_two_bar_signal() -> None:
    bars = make_day(
        closes={"09:40": "101", "09:41": "100", "09:42": "101", "09:43": "102"}
    )

    outcome = evaluate_day(DAY, bars)

    assert _trade(outcome[2]).signal_time == "09:43"


def test_a_close_below_h_resets_the_run() -> None:
    bars = make_day(closes={"09:40": "101", "09:41": "97", "09:42": "101"})

    outcome = evaluate_day(DAY, bars)

    assert outcome[2].status == "no_trade"


def test_last_signal_bar_is_0958_with_entry_at_0959() -> None:
    bars = make_day(closes={"09:58": "101"}, opens={"09:59": "100"})

    outcome = evaluate_day(DAY, bars)

    trade = _trade(outcome[1])
    assert trade.signal_time == "09:58"
    assert trade.entry_time == "09:59"
    assert trade.entry_price == Decimal("100")


def test_two_bar_signal_ending_at_0958_is_allowed() -> None:
    bars = make_day(closes={"09:57": "101", "09:58": "101"})

    outcome = evaluate_day(DAY, bars)

    assert _trade(outcome[2]).signal_time == "09:58"
    assert _trade(outcome[2]).entry_time == "09:59"


def test_a_close_above_h_only_at_0959_is_not_a_signal() -> None:
    bars = make_day(closes={"09:59": "101"})

    outcome = evaluate_day(DAY, bars)

    assert outcome[1].status == "no_trade"
    assert outcome[2].status == "no_trade"


def test_no_signal_on_a_complete_day_is_a_no_trade_day() -> None:
    outcome = evaluate_day(DAY, make_day())

    assert outcome[1].status == "no_trade"
    assert outcome[1].incomplete_reason is None


def test_missing_bar_makes_the_day_incomplete_not_no_trade() -> None:
    bars = make_day(closes={"09:40": "101"}, skip=("09:45",))

    outcome = evaluate_day(DAY, bars)

    assert outcome[1].status == "incomplete"
    assert outcome[1].incomplete_reason == INCOMPLETE_MISSING
    assert outcome[1].trade is None


def test_missing_opening_bar_is_incomplete_even_without_a_signal() -> None:
    outcome = evaluate_day(DAY, make_day(skip=("09:32",)))

    assert outcome[1].status == "incomplete"
    assert outcome[2].status == "incomplete"


def test_no_bars_at_all_is_incomplete_missing() -> None:
    outcome = evaluate_day(DAY, [])

    assert outcome[1].incomplete_reason == INCOMPLETE_MISSING


def test_duplicate_minute_is_incomplete() -> None:
    dup = _bar(DAY, 9 * 60 + 40, o="99", h="101", low="98", c="101")
    outcome = evaluate_day(DAY, make_day(closes={"09:40": "101"}, extra=(dup,)))

    assert outcome[1].incomplete_reason == INCOMPLETE_DUPLICATE


def test_non_positive_price_in_the_window_is_incomplete() -> None:
    outcome = evaluate_day(DAY, make_day(opens={"09:31": "0"}))

    assert outcome[1].status == "incomplete"
    assert outcome[1].incomplete_reason == INCOMPLETE_INVALID_PRICE


def test_bars_after_ten_do_not_change_the_result() -> None:
    later = tuple(
        _bar(DAY, minute, o="500", h="600", low="400", c="550")
        for minute in range(10 * 60 + 1, 13 * 60)
    )
    closes = {"09:40": "101"}
    opens = {"09:41": "100", "10:00": "101"}

    with_later = evaluate_day(DAY, make_day(closes=closes, opens=opens, extra=later))
    without = evaluate_day(DAY, make_day(closes=closes, opens=opens))

    assert with_later == without


def test_early_close_day_uses_the_same_09_30_to_10_window() -> None:
    # 2026-11-27 closes at 13:00 ET. The window is unaffected: 31 bars through 10:00.
    early = date(2026, 11, 27)
    bars = make_day(
        early, closes={"09:40": "101"}, opens={"09:41": "100", "10:00": "101"}
    )

    outcome = evaluate_day(early, bars)

    assert _trade(outcome[1]).gross_bp == Decimal("100")


def test_bars_from_another_date_are_ignored() -> None:
    other = make_day(date(2026, 6, 2), closes={"09:40": "101"})

    outcome = evaluate_day(DAY, other)

    assert outcome[1].status == "incomplete"
    assert outcome[1].incomplete_reason == INCOMPLETE_MISSING


def test_bar_rejects_naive_datetime_and_float_prices() -> None:
    with pytest.raises(ValueError):
        Bar(datetime(2026, 6, 1, 9, 30), Decimal(1), Decimal(1), Decimal(1), Decimal(1))
    with pytest.raises(TypeError):
        Bar(
            datetime(2026, 6, 1, 9, 30, tzinfo=ZoneInfo("America/New_York")),
            1.0,  # type: ignore[arg-type]
            Decimal(1),
            Decimal(1),
            Decimal(1),
        )


def test_cost_subtraction_and_drawdown_on_known_trades() -> None:
    def outcome(index: int, gross: str) -> DayOutcome:
        trade = Trade(
            session_date=date(2026, 6, index),
            signal_time="09:40",
            entry_time="09:41",
            entry_price=Decimal(100),
            exit_time="10:00",
            exit_price=Decimal(101),
            gross_bp=Decimal(gross),
        )
        return DayOutcome(trade.session_date, "trade", None, Decimal(100), trade)

    stats = summarize(
        "NVDA", 1, [outcome(1, "100"), outcome(2, "-50"), outcome(3, "30")]
    )
    by_cost = {row.cost_bp: row for row in stats.costs}

    assert by_cost[0].total_bp == Decimal("80")
    assert by_cost[0].mean_bp == Decimal(80) / 3
    assert by_cost[0].win_rate == Decimal(2) / 3
    assert by_cost[0].max_drawdown_bp == Decimal("50")

    assert by_cost[10].total_bp == Decimal("50")
    assert by_cost[10].max_drawdown_bp == Decimal("60")

    assert by_cost[25].total_bp == Decimal("5")
    assert by_cost[25].max_drawdown_bp == Decimal("75")


def test_replay_counts_sum_to_sessions() -> None:
    sessions = [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)]
    bars_by_day = {
        date(2026, 6, 1): make_day(
            date(2026, 6, 1),
            closes={"09:40": "101"},
            opens={"09:41": "100", "10:00": "101"},
        ),
        date(2026, 6, 2): make_day(date(2026, 6, 2)),
        # 2026-06-03 has no bars at all.
    }

    result = replay_symbol("NVDA", sessions, bars_by_day)[1]

    assert result.sessions == 3
    assert result.trade_days == 1
    assert result.no_trade_days == 1
    assert result.incomplete_days == 1
    assert result.scored_days == 2
    assert result.scored_days + result.incomplete_days == result.sessions
    assert result.incomplete == ((date(2026, 6, 3), INCOMPLETE_MISSING),)


def test_replay_rejects_duplicate_sessions() -> None:
    with pytest.raises(ValueError):
        replay_symbol("NVDA", [DAY, DAY], {})


def test_closed_prefix_and_replay_share_the_last_eligible_two_bar_signal() -> None:
    bars = make_day(closes={"09:57": "101", "09:58": "102"})
    through_0958 = [
        bar for bar in bars if (bar.start.hour, bar.start.minute) <= (9, 58)
    ]
    signal = opening_range_signal(DAY, through_0958, 2)
    assert signal is not None
    assert (
        signal.start.strftime("%H:%M") == _trade(evaluate_day(DAY, bars)[2]).signal_time
    )
    assert opening_range_signal(DAY, through_0958[:-1], 2) is None
    assert opening_range_signal(DAY, through_0958[:1] + through_0958[2:], 2) is None

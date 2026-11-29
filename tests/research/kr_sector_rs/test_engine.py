from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from research.kr_sector_rs.engine import (
    DailyBar,
    MinuteBar,
    SectorAssignment,
    StudyInputs,
    day_features,
    run_study,
    sector_strengths,
    select_candidates,
)

KST = ZoneInfo("Asia/Seoul")


def _daily_rows(decision_day: date, *, sectors: int = 3, received_after=None):
    decision_at = datetime.combine(decision_day, time(9, 15), tzinfo=KST)
    dates = [
        date.fromordinal(decision_day.toordinal() - offset)
        for offset in range(127, 0, -1)
    ]
    rows = []
    assignments = []
    for sector in range(1, sectors + 1):
        rate = Decimal("0.012") - Decimal(sector - 1) * Decimal("0.004")
        for member in range(3):
            symbol = f"{sector:02}{member:04}"
            for index, day in enumerate(dates):
                rows.append(
                    DailyBar(
                        day,
                        symbol,
                        (Decimal(100) * (Decimal(1) + rate) ** index).quantize(
                            Decimal("0.000001")
                        ),
                        received_after or decision_at - timedelta(days=1),
                    )
                )
            assignments.append(
                SectorAssignment(symbol, sector, decision_at - timedelta(days=2))
            )
    return decision_at, tuple(rows), tuple(assignments)


def test_sector_features_are_point_in_time_and_rank_is_deterministic():
    day = date(2024, 6, 3)
    decision_at, rows, assignments = _daily_rows(day)
    # Late bars and a late sector assignment must not affect the earlier decision.
    rows += (
        DailyBar(
            day - timedelta(days=1),
            "990000",
            Decimal("999"),
            decision_at + timedelta(seconds=1),
        ),
    )
    assignments += (SectorAssignment("990000", 1, decision_at + timedelta(seconds=1)),)
    sectors, members = sector_strengths(
        decision_day=day,
        decision_at=decision_at,
        daily_bars=rows,
        assignments=assignments,
    )
    assert [sectors[key].rank for key in (1, 2, 3)] == [1, 2, 3]
    assert sectors[1].top_third
    assert not sectors[2].top_third
    assert sectors[1].returns[0] > sectors[2].returns[0] > sectors[3].returns[0]
    assert sectors[1].breadth_above_sma50 == Decimal(1)
    assert "990000" not in members


def test_opening_candidate_generator_requires_complete_known_bars_and_breaks_ties_by_symbol():
    day = date(2024, 6, 3)
    decision_at = datetime.combine(day, time(9, 15), tzinfo=KST)
    bars = []
    for index in range(23):
        symbol = f"{index:06}"
        for minute in range(15):
            bars.append(
                MinuteBar(
                    day,
                    symbol,
                    time(9, minute),
                    Decimal(100),
                    Decimal("100.1"),
                    Decimal("99.9"),
                    Decimal(100)
                    if minute < 14
                    else Decimal("101.1") + Decimal(index) / Decimal(100),
                    Decimal(1),
                    Decimal(10),
                    decision_at - timedelta(seconds=1),
                )
            )
    bars = [
        bar
        for bar in bars
        if not (bar.symbol in {"000000", "000020"} and bar.start == time(9, 7))
    ]
    bars += [
        MinuteBar(
            day,
            "000020",
            time(9, 7),
            Decimal(100),
            Decimal(100),
            Decimal(100),
            Decimal(100),
            Decimal(1),
            Decimal(10),
            decision_at + timedelta(seconds=1),
        )
    ]
    features = day_features(day, bars, decision_at)
    selected = select_candidates(features)
    assert features["000000"].status == "incomplete_opening_window"
    assert features["000020"].status == "incomplete_opening_window"
    assert len(selected["breakout"]) == 9
    assert "000001" in features
    assert "000021" in selected["breakout"]
    assert "000022" not in selected["breakout"]  # the 20-name cap breaks ties by symbol


def test_arms_match_daily_entries_and_report_missed_winners_and_avoided_losses():
    day = date(2024, 6, 3)
    next_day = date(2024, 6, 4)
    decision_at, daily_rows, assignments = _daily_rows(day, sectors=6)
    minute_bars = []
    for sector in range(1, 7):
        # The strongest sectors (1, 2) are pullback candidates for this session.
        ret15 = Decimal("-0.03") + Decimal(sector - 1) * Decimal("0.012")
        outcome = (
            Decimal("0.02")
            if sector == 1
            else Decimal("-0.03")
            if sector == 3
            else Decimal("0.005")
        )
        for member in range(3):
            symbol = f"{sector:02}{member:04}"
            close = Decimal(100) * (Decimal(1) + ret15)
            for minute in range(15):
                minute_bars.append(
                    MinuteBar(
                        day,
                        symbol,
                        time(9, minute),
                        Decimal(100),
                        Decimal("100.5")
                        if minute < 5
                        else max(close, Decimal("100.5")),
                        Decimal("99.5"),
                        close if minute == 14 else Decimal(100),
                        Decimal(10),
                        Decimal(100),
                        decision_at - timedelta(seconds=1),
                    )
                )
            minute_bars.append(
                MinuteBar(
                    day,
                    symbol,
                    time(9, 15),
                    Decimal(100),
                    Decimal(100),
                    Decimal(100),
                    Decimal(100),
                    Decimal(10),
                    Decimal(100),
                    decision_at + timedelta(minutes=1),
                )
            )
            minute_bars.append(
                MinuteBar(
                    next_day,
                    symbol,
                    time(15, 19),
                    Decimal(100),
                    Decimal(100),
                    Decimal(100),
                    Decimal(100),
                    Decimal(10),
                    Decimal(100),
                    datetime.combine(next_day, time(15, 20), tzinfo=KST),
                )
            )
            # Set the exit low as a return label without changing entry/feature bars.
            minute_bars[-1] = MinuteBar(
                next_day,
                symbol,
                time(15, 19),
                Decimal(100),
                Decimal(100),
                Decimal(100) * (Decimal(1) + outcome),
                Decimal(100),
                Decimal(10),
                Decimal(100),
                datetime.combine(next_day, time(15, 20), tzinfo=KST),
            )
    inputs = StudyInputs(
        sessions=(day,),
        sessions_with_next=(day, next_day),
        daily_bars=daily_rows,
        assignments=assignments,
        minute_bars=tuple(minute_bars),
    )
    result = run_study(inputs)
    leg = result["legs"]["pullback"]
    arms = leg["arms"]
    assert arms["A_price_only"]["entries"] == 9
    assert arms["B_sector_top_third"]["entries"] == 6
    assert arms["C_price_only_matched"]["entries"] == 6
    assert leg["sector_removed_missed_winners"] == 0
    assert leg["sector_removed_wrong_signals"] == 3
    assert leg["sector_removed_losses_avoided"] == "0.102"
    assert arms["A_price_only"]["non_entry_sessions"] == 0
    assert arms["B_sector_top_third"]["per_year"]["2024"]["entries"] == 6

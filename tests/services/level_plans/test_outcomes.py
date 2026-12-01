from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans.outcomes import (
    Levels,
    Minute,
    OutcomeRow,
    aggregate,
    evaluate,
)

pytestmark = pytest.mark.unit
START = datetime(2026, 12, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
EXPIRY = START + 10 * MINUTE
LEVELS = Levels(Decimal(100), Decimal(110), Decimal(90), Decimal(95), EXPIRY)


def bar(index, low=99, high=106, close=101, *, volume=1, received_at=None):
    start = START + index * MINUTE
    return Minute(
        start,
        received_at or start + MINUTE,
        Decimal(low),
        Decimal(high),
        Decimal(close),
        Decimal(volume),
    )


@pytest.mark.parametrize(
    ("bars", "now", "outcome", "exit_reference"),
    [
        ([bar(0, low=85, high=120)], START + MINUTE, "pending", None),
        ([bar(0), bar(1, low=90)], EXPIRY, "stopped", 90),
        ([bar(0), bar(1, high=110), bar(2, low=85)], EXPIRY, "target_hit", 110),
        ([bar(0), bar(1, low=90, high=110)], EXPIRY, "ambiguous_same_bar", None),
        ([bar(0), bar(1, low=92, close=94)], EXPIRY, "invalidated", 94),
        ([bar(0), bar(1, close=105)], EXPIRY, "expired_open", 105),
        ([bar(0, low=101)], EXPIRY, "not_touched", None),
        ([bar(0, low=101)], START + MINUTE, "pending", None),
        ([], EXPIRY, "no_minute_bars", None),
        ([bar(0, volume=0), bar(1, low=101)], EXPIRY, "not_touched", None),
        ([bar(0, received_at=EXPIRY + MINUTE)], EXPIRY, "no_minute_bars", None),
        ([bar(-1), bar(0, low=101), bar(1)], START + MINUTE, "pending", None),
        ([bar(0), bar(9, close=105)], EXPIRY, "expired_open", 101),
    ],
)
def test_outcome_rules(bars, now, outcome, exit_reference):
    result = evaluate(LEVELS, bars, cutoff_at=START, evaluated_at=now)
    assert result.outcome == outcome
    assert result.exit_reference == exit_reference
    if exit_reference is not None:
        gross = Decimal(exit_reference) / 100 - 1
        assert result.gross_return == gross
        assert result.net_return_10bp == gross - Decimal("0.001")
        assert result.net_return_25bp == gross - Decimal("0.0025")
    else:
        assert result.gross_return is None


def test_touch_is_distinct_from_exit_and_excursions():
    result = evaluate(
        LEVELS,
        [bar(0, low=85, high=120), bar(1, low=97, high=110), bar(2, low=85)],
        cutoff_at=START,
        evaluated_at=EXPIRY,
    )
    assert result.touched_at == START
    assert result.touch_label == "touch, not a fill"
    assert result.entry_reference == Decimal(100)
    assert result.exit_at == START + MINUTE
    assert result.mfe_pct == Decimal(10)
    assert result.mae_pct == Decimal(-3)


def test_watch_reason_has_precedence():
    result = evaluate(
        None,
        [],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        watch_reason="missing_bars",
        unreconciled_close=True,
    )
    assert (result.outcome, result.reason) == ("not_evaluated", "missing_bars")


def test_unreconciled_close_is_excluded():
    result = evaluate(
        LEVELS,
        [bar(0)],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        unreconciled_close=True,
    )
    assert result.outcome == "excluded_unreconciled_close"


def test_aggregate_by_market_board_and_rank():
    def row(rank, bars, *, market="kr", board="buy"):
        result = evaluate(LEVELS, bars, cutoff_at=START, evaluated_at=EXPIRY)
        return OutcomeRow(
            **result.model_dump(),
            plan_id=rank or 0,
            market=market,
            board=board,
            rank=rank,
            symbol="123456",
            valid_until=EXPIRY,
            cutoff_at=START,
            mock_only=True,
            scoring_run_id=None,
        )

    target = [bar(0), bar(1, high=110)]
    never = [bar(0, low=101)]
    groups = {
        (g.market, g.board, g.rank_bucket): g
        for g in aggregate(
            [
                row(1, target),
                row(5, never),
                row(2, []),
                row(6, target),
                row(11, never),
                row(21, []),
                row(1, target, market="kr_nxt"),
                row(1, never, board="sell"),
                row(None, never),
            ]
        )
    }
    assert len(groups) == 6
    group = groups["kr", "buy", "1-5"]
    assert group.counts == {"target_hit": 1, "not_touched": 1, "no_minute_bars": 1}
    assert group.touch_rate == Decimal("0.5")
    assert group.target_first_rate == Decimal(1)
    assert group.mean_net_return_10bp == Decimal("0.099")
    assert group.mean_net_return_25bp == Decimal("0.0975")
    assert group.mean_mfe_pct == Decimal(10)
    assert group.mean_mae_pct == Decimal(-1)
    assert groups["kr", "buy", "21+"].touch_rate is None
    assert groups["kr", "buy", "11-20"].target_first_rate is None

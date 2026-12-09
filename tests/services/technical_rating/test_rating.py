from math import sin

import pytest

from app.services.technical_rating import (
    MA_KEYS,
    OSC_KEYS,
    Bar,
    aggregate,
    awesome,
    bull_bear,
    calculate,
    compare,
    directional,
    ichimoku,
    reversal,
    stochastic,
)


@pytest.mark.parametrize(
    ("rule", "buy", "neutral", "sell"),
    [
        (compare, (101, 100), (100, 100), (99, 100)),
        (ichimoku, (5, 4, 3, 2, 1), (5, 4, 3, 2, 2), (1, 2, 3, 4, 5)),
        (reversal, (25, 24, 30, 70), (30, 28, 30, 70), (75, 76, 30, 70)),
        (stochastic, (19, 18), (20, 18), (81, 82)),
        (
            reversal,
            (-110, -120, -100, 100),
            (-100, -110, -100, 100),
            (110, 120, -100, 100),
        ),
        (directional, (25, 24, 20, 10), (20, 19, 20, 10), (24, 25, 10, 20)),
        (awesome, (1, 0, -1), (1, 2, 3), (-1, 0, 1)),
        (awesome, (2, 1, 3), (3, 2, 1), (-2, -1, -3)),
        (compare, (2, 1), (0, 0), (-2, -1)),
        (compare, (0, -1), (1, 1), (-1, 0)),
        (reversal, (-85, -86, -80, -20), (-80, -81, -80, -20), (-15, -14, -80, -20)),
        (bull_bear, (1, 1, 2, -1, -2), (0, 1, 2, -1, -2), (-1, 1, 2, -1, -2)),
    ],
    ids=[
        "ma",
        "ichimoku",
        "rsi",
        "stoch",
        "cci",
        "adx",
        "ao-cross",
        "ao-turn",
        "momentum",
        "macd",
        "williams",
        "bull-bear",
    ],
)
def test_component_vote(rule, buy, neutral, sell):
    assert rule(*buy) == 1
    assert rule(*neutral) == 0
    assert rule(*sell) == -1


def test_stochastic_rsi_requires_trend():
    assert stochastic(19, 18, -1, rsi=True) == 1
    assert stochastic(19, 18, 1, rsi=True) == 0
    assert stochastic(81, 82, 1, rsi=True) == -1
    assert stochastic(81, 82, -1, rsi=True) == 0


def test_all_is_equal_weight_mean_of_group_means():
    votes = dict.fromkeys(MA_KEYS, 1) | dict.fromkeys(OSC_KEYS, -1)
    votes["RSI"] = 1
    rating = aggregate(votes, {})
    assert rating.ma == 1
    assert rating.other == pytest.approx(-9 / 11)
    assert rating.overall == pytest.approx(1 / 11)
    del votes["RSI"]
    assert aggregate(votes, {"RSI": "insufficient_history"}).overall is None


@pytest.mark.parametrize(("trend", "expected"), [(1, 1), (-1, -1)])
def test_settled_bar_fixture(trend, expected):
    bars = []
    for index in range(400):
        close = 500 + trend * index + sin(index / 2) * 2.5
        bars.append(Bar(close + 0.4, close - 0.4, close, 100))
    rating = calculate(bars)
    assert set(rating.votes) == set(MA_KEYS + OSC_KEYS)
    assert rating.missing_reasons == {}
    for period in (10, 20, 30, 50, 100, 200):
        assert rating.votes[f"SMA{period}"] == expected
        assert rating.votes[f"EMA{period}"] == expected
    assert rating.votes["VWMA20"] == expected


@pytest.mark.parametrize(("trend", "expected"), [(1, 1), (0, 0), (-1, -1)])
def test_ultimate_oscillator_distinguishes_thresholds(trend, expected):
    closes = [100 + trend * index for index in range(29)]
    rating = calculate(
        [Bar(close + 0.25, close - 0.25, close, 100) for close in closes]
    )
    assert rating.votes["UO"] == expected


def test_missing_session_and_undefined_are_distinct_from_neutral():
    assert set(calculate([]).missing_reasons.values()) == {"missing_session_bar"}
    rating = calculate([Bar(10, 10, 10, 0)] * 400)
    assert rating.votes["SMA200"] == 0
    assert rating.votes["EMA200"] == 0
    assert rating.missing_reasons["VWMA20"] == "undefined_indicator"
    assert rating.missing_reasons["UO"] == "undefined_indicator"
    assert rating.overall is None

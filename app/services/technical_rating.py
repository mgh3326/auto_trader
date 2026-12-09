"""Published TradingView Technical Ratings voting rules for settled daily OHLCV."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import isclose, isfinite
from statistics import fmean

DEFINITION_VERSION = "technical-rating/v1"
REFERENCE_URL = (
    "https://www.tradingview.com/support/solutions/43000614331-technical-ratings/"
)
PERIODS = (10, 20, 30, 50, 100, 200)
HISTORY_LIMIT = 400
MA_KEYS = tuple(f"{kind}{n}" for kind in ("SMA", "EMA") for n in PERIODS) + (
    "HullMA9",
    "VWMA20",
    "Ichimoku",
)
OSC_KEYS = (
    "RSI",
    "Stoch",
    "CCI",
    "ADX",
    "AO",
    "Mom",
    "MACD",
    "StochRSI",
    "WR",
    "BBPower",
    "UO",
)


@dataclass(frozen=True, slots=True)
class Bar:
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class Rating:
    votes: dict[str, int]
    missing_reasons: dict[str, str]
    ma: float | None
    other: float | None
    overall: float | None


def vote(buy: bool, sell: bool) -> int:
    return int(buy) - int(sell)


def compare(value: float, reference: float) -> int:
    if isclose(value, reference, rel_tol=1e-12, abs_tol=1e-12):
        return 0
    return vote(value > reference, value < reference)


def reversal(value: float, previous: float, lower: float, upper: float) -> int:
    return vote(value < lower and value > previous, value > upper and value < previous)


def stochastic(k: float, d: float, trend: int = 0, *, rsi: bool = False) -> int:
    return vote(
        k < 20 and d < 20 and compare(k, d) > 0 and (not rsi or trend < 0),
        k > 80 and d > 80 and compare(k, d) < 0 and (not rsi or trend > 0),
    )


def ichimoku(close: float, conversion: float, base: float, a: float, b: float) -> int:
    return vote(close > conversion > base > a > b, close < conversion < base < a < b)


def directional(adx: float, previous: float, plus: float, minus: float) -> int:
    return vote(
        adx > 20 and adx > previous and plus > minus,
        adx > 20 and adx < previous and plus < minus,
    )


def awesome(value: float, previous: float, older: float) -> int:
    return vote(
        value > 0 and (previous <= 0 or value > previous < older),
        value < 0 and (previous >= 0 or value < previous > older),
    )


def bull_bear(
    trend: int, bull: float, last_bull: float, bear: float, last_bear: float
) -> int:
    return vote(
        trend > 0 and bear < 0 and bear > last_bear,
        trend < 0 and bull > 0 and bull < last_bull,
    )


def aggregate(votes: dict[str, int], missing: dict[str, str]) -> Rating:
    ma = (
        fmean(votes[key] for key in MA_KEYS)
        if all(key in votes for key in MA_KEYS)
        else None
    )
    other = (
        fmean(votes[key] for key in OSC_KEYS)
        if all(key in votes for key in OSC_KEYS)
        else None
    )
    overall = fmean((ma, other)) if ma is not None and other is not None else None
    return Rating(votes, missing, ma, other, overall)


def _smooth(values: Sequence[float], alpha: float, seed: int = 1) -> list[float]:
    result = [fmean(values[:seed])]
    for value in values[seed:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def _ema(values: Sequence[float], period: int) -> list[float]:
    return _smooth(values, 2 / (period + 1))


def _rma(values: Sequence[float], period: int = 14) -> list[float]:
    return _smooth(values, 1 / period, period)


def _wma(values: Sequence[float]) -> float:
    return sum(index * value for index, value in enumerate(values, 1)) / (
        len(values) * (len(values) + 1) / 2
    )


def _percent(value: float, low: float, high: float) -> float | None:
    return 100 * (value - low) / (high - low) if high > low else None


def _stoch_lines(raw: Sequence[float | None]) -> tuple[float, float] | None:
    if len(raw) != 5 or any(value is None for value in raw):
        return None
    values = [value for value in raw if value is not None]
    k = [fmean(values[index : index + 3]) for index in range(3)]
    return k[-1], fmean(k)


def _cci(values: Sequence[float]) -> float | None:
    window = values[-20:]
    average = fmean(window)
    deviation = fmean(abs(value - average) for value in window)
    return (window[-1] - average) / (0.015 * deviation) if deviation else None


def _directional(bars: Sequence[Bar]) -> int:
    tr, plus, minus = [], [], []
    for previous, current in zip(bars, bars[1:], strict=False):
        tr.append(max(current.high, previous.close) - min(current.low, previous.close))
        up, down = current.high - previous.high, previous.low - current.low
        plus.append(up if up > max(0, down) else 0.0)
        minus.append(down if down > max(0, up) else 0.0)
    plus_di, minus_di = _rma(plus), _rma(minus)
    dx = []
    for high, low, true_range in zip(plus_di, minus_di, _rma(tr), strict=True):
        dx.append(
            100 * abs(high - low) / (high + low) if true_range and high + low else 0.0
        )
    adx = _rma(dx)
    return directional(adx[-1], adx[-2], plus_di[-1], minus_di[-1])


def calculate(bars: Sequence[Bar]) -> Rating:
    """Calculate the last bar's votes from oldest-first, single-symbol history."""
    votes: dict[str, int] = {}
    missing = dict.fromkeys((*MA_KEYS, *OSC_KEYS), "insufficient_history")
    if not bars:
        return aggregate(votes, dict.fromkeys(missing, "missing_session_bar"))
    bars = bars[-HISTORY_LIMIT:]
    if any(
        not all(isfinite(value) for value in (bar.high, bar.low, bar.close, bar.volume))
        or not 0 < bar.low <= bar.close <= bar.high
        or bar.volume < 0
        for bar in bars
    ):
        return aggregate(votes, dict.fromkeys(missing, "invalid_bar"))

    def record(key: str, value: int | None) -> None:
        if value is None:
            missing[key] = "undefined_indicator"
        else:
            votes[key] = value
            del missing[key]

    size = len(bars)
    closes = [bar.close for bar in bars]
    close = closes[-1]
    for period in PERIODS:
        if size >= period:
            record(f"SMA{period}", compare(close, fmean(closes[-period:])))
            record(f"EMA{period}", compare(close, _ema(closes, period)[-1]))
    if size >= 11:
        hull = [
            2 * _wma(closes[end - 4 : end]) - _wma(closes[end - 9 : end])
            for end in range(size - 2, size + 1)
        ]
        record("HullMA9", compare(close, _wma(hull)))
    if size >= 20:
        window = bars[-20:]
        volume = sum(bar.volume for bar in window)
        record(
            "VWMA20",
            compare(close, sum(bar.close * bar.volume for bar in window) / volume)
            if volume
            else None,
        )
    if size >= 52:

        def midpoint(period: int) -> float:
            window = bars[-period:]
            return (
                min(bar.low for bar in window) + max(bar.high for bar in window)
            ) / 2

        conversion, base = midpoint(9), midpoint(26)
        record(
            "Ichimoku",
            ichimoku(close, conversion, base, fmean((conversion, base)), midpoint(52)),
        )

    if size >= 16:
        changes = [
            value - prev for prev, value in zip(closes, closes[1:], strict=False)
        ]
        gains = _rma([max(delta, 0) for delta in changes])
        losses = _rma([max(-delta, 0) for delta in changes])
        rsi = [
            100 * gain / (gain + loss) if gain + loss else 50.0
            for gain, loss in zip(gains, losses, strict=True)
        ]
        record("RSI", reversal(rsi[-1], rsi[-2], 30, 70))
        if len(rsi) >= 18 and size >= 50:
            windows = [rsi[end - 14 : end] for end in range(len(rsi) - 4, len(rsi) + 1)]
            lines = _stoch_lines(
                [_percent(window[-1], min(window), max(window)) for window in windows]
            )
            trend = compare(close, _ema(closes, 50)[-1])
            record("StochRSI", stochastic(*lines, trend, rsi=True) if lines else None)
    if size >= 18:
        windows = [bars[end - 14 : end] for end in range(size - 4, size + 1)]
        lines = _stoch_lines(
            [
                _percent(
                    window[-1].close,
                    min(bar.low for bar in window),
                    max(bar.high for bar in window),
                )
                for window in windows
            ]
        )
        record("Stoch", stochastic(*lines) if lines else None)
    if size >= 21:
        typical = [(bar.high + bar.low + bar.close) / 3 for bar in bars]
        current_cci, last_cci = _cci(typical), _cci(typical[:-1])
        record(
            "CCI",
            reversal(current_cci, last_cci, -100, 100)
            if current_cci is not None and last_cci is not None
            else None,
        )
    if size >= 29:
        record("ADX", _directional(bars))
        buying, true_range = [], []
        for previous, current in zip(bars[-29:], bars[-28:], strict=False):
            low = min(current.low, previous.close)
            buying.append(current.close - low)
            true_range.append(max(current.high, previous.close) - low)
        ranges = [sum(true_range[-period:]) for period in (7, 14, 28)]
        if all(ranges):
            uo = (
                100
                * sum(
                    weight * sum(buying[-period:]) / span
                    for period, weight, span in zip(
                        (7, 14, 28), (4, 2, 1), ranges, strict=True
                    )
                )
                / 7
            )
            record("UO", vote(uo > 70, uo < 30))
        else:
            record("UO", None)
    if size >= 36:
        median = [(bar.high + bar.low) / 2 for bar in bars]
        values = [
            fmean(median[end - 5 : end]) - fmean(median[end - 34 : end])
            for end in range(size - 2, size + 1)
        ]
        record("AO", awesome(values[2], values[1], values[0]))
    if size >= 12:
        record("Mom", compare(close - closes[-11], closes[-2] - closes[-12]))
    if size >= 34:
        macd = [
            fast - slow
            for fast, slow in zip(_ema(closes, 12), _ema(closes, 26), strict=True)
        ]
        record("MACD", compare(macd[-1], _ema(macd, 9)[-1]))
    if size >= 15:
        wr = [
            _percent(
                window[-1].close,
                min(bar.low for bar in window),
                max(bar.high for bar in window),
            )
            for window in (bars[-14:], bars[-15:-1])
        ]
        current, previous = wr
        record(
            "WR",
            reversal(current - 100, previous - 100, -80, -20)
            if current is not None and previous is not None
            else None,
        )
    if size >= 50:
        trend = compare(close, _ema(closes, 50)[-1])
        previous, current = _ema(closes, 13)[-2:]
        last, bar = bars[-2:]
        record(
            "BBPower",
            bull_bear(
                trend,
                bar.high - current,
                last.high - previous,
                bar.low - current,
                last.low - previous,
            ),
        )

    return aggregate(votes, missing)

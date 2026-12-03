"""Pre-registered KR 200-session breakout rule and its outcome math (hk 8231).

Pure functions over settled daily bars. No database, network, clock or broker
access: callers load settled bars and pass them in. The constants below are
the pre-registered values from ``decision/2026-12-03/at-kr-swing-200d-hypothesis``
and are locked by name in the tests. hk 8230 (corpus replay) imports from here
when it lands; do not copy these values anywhere else.

Bars are ascending by session. The last bar of a sequence is the signal
session. Every bar passed in must already be settled (the caller enforces the
settlement rule); this module never decides settlement.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from statistics import median

RULE_VERSION = "kr-swing-200d-v1"

#: Signal: confirmed close is above the highest high of the prior N sessions.
BREAKOUT_LOOKBACK = 200
#: Trend alignment: SMA20 > SMA60 > SMA120, all on closes through the signal.
SMA_SHORT, SMA_MID, SMA_LONG = 20, 60, 120
#: Liquidity: median traded value (KRW) over the last VALUE_WINDOW sessions.
VALUE_WINDOW = 20
VALUE_FLOOR_KRW = Decimal("3000000000")
#: Control ranking: 20-session return rank plus median traded value rank.
RELATIVE_STRENGTH_WINDOW = 20

#: Entry is the next KRX regular-session open. An open more than GAP_CAP above
#: the signal close is unfilled (the cap is measured on the open, not the close).
GAP_CAP = Decimal("0.03")
TARGET_RETURN = Decimal("0.10")
STOP_RETURN = Decimal("-0.07")
#: Round-trip cost in return units (25 bp).
ROUND_TRIP_COST = Decimal("0.0025")
HORIZONS: tuple[int, ...] = (1, 5, 20)
TOUCH_WINDOW = 20

#: Display-check symbols. Recorded, but excluded from performance readings.
DISPLAY_ONLY_SYMBOLS: frozenset[str] = frozenset({"267260", "034020"})

#: KRX regular session opens at 09:00 KST.
REGULAR_OPEN = time(9, 0)

GROUP_A = "A"  # full pre-registered rule
GROUP_B = "B"  # breakout condition only
GROUP_C = "C"  # rank-matched control, same count as A on the same session


@dataclass(frozen=True)
class Bar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    value: Decimal


@dataclass(frozen=True)
class Evaluation:
    """Conditions of the signal session, each with its value.

    ``group_a`` is the pre-registered rule. ``group_b`` is the breakout alone,
    which is the first condition of A and is always recorded.
    """

    session: date
    close: Decimal
    prior_high: Decimal
    breakout: bool
    sma: Mapping[int, Decimal]
    aligned: bool
    median_value: Decimal
    value_ok: bool
    relative_strength: Decimal

    @property
    def group_a(self) -> bool:
        return self.breakout and self.aligned and self.value_ok

    @property
    def group_b(self) -> bool:
        return self.breakout

    def conditions(self) -> dict[str, object]:
        """JSON-safe condition record. Decimals become exact strings."""
        return {
            "breakout": self.breakout,
            "close": str(self.close),
            "prior_high": str(self.prior_high),
            "sma20": str(self.sma[SMA_SHORT]),
            "sma60": str(self.sma[SMA_MID]),
            "sma120": str(self.sma[SMA_LONG]),
            "aligned": self.aligned,
            "median_value_krw": str(self.median_value),
            "value_ok": self.value_ok,
            "relative_strength_20": str(self.relative_strength),
        }


def _sma(closes: Sequence[Decimal], window: int) -> Decimal:
    return sum(closes[-window:], Decimal(0)) / Decimal(window)


def evaluate(bars: Sequence[Bar]) -> Evaluation | None:
    """Evaluate the signal on the last bar. ``None`` when history is short."""
    needed = max(BREAKOUT_LOOKBACK + 1, SMA_LONG, RELATIVE_STRENGTH_WINDOW + 1)
    if len(bars) < needed:
        return None
    last = bars[-1]
    prior = bars[-BREAKOUT_LOOKBACK - 1 : -1]
    prior_high = max(bar.high for bar in prior)
    closes = [bar.close for bar in bars]
    sma = {n: _sma(closes, n) for n in (SMA_SHORT, SMA_MID, SMA_LONG)}
    median_value = Decimal(median([bar.value for bar in bars[-VALUE_WINDOW:]]))
    base = closes[-RELATIVE_STRENGTH_WINDOW - 1]
    relative_strength = last.close / base - Decimal(1)
    return Evaluation(
        session=last.session,
        close=last.close,
        prior_high=prior_high,
        breakout=last.close > prior_high,
        sma=sma,
        aligned=sma[SMA_SHORT] > sma[SMA_MID] > sma[SMA_LONG],
        median_value=median_value,
        value_ok=median_value >= VALUE_FLOOR_KRW,
        relative_strength=relative_strength,
    )


def select_control(
    candidates: Mapping[str, tuple[Decimal, Decimal]],
    *,
    count: int,
    exclude: frozenset[str] = frozenset(),
) -> list[str]:
    """Pick ``count`` control symbols by rank, deterministically.

    ``candidates`` maps symbol to (relative strength, median traded value).
    Each symbol scores its rank on relative strength plus its rank on traded
    value (rank 1 = highest). Lowest score wins; ties break on symbol.
    """
    if count <= 0:
        return []
    pool = {sym: pair for sym, pair in candidates.items() if sym not in exclude}
    if not pool:
        return []
    by_rs = sorted(pool, key=lambda s: (-pool[s][0], s))
    by_tv = sorted(pool, key=lambda s: (-pool[s][1], s))
    rs_rank = {sym: index + 1 for index, sym in enumerate(by_rs)}
    tv_rank = {sym: index + 1 for index, sym in enumerate(by_tv)}
    ordered = sorted(pool, key=lambda s: (rs_rank[s] + tv_rank[s], s))
    return ordered[:count]


@dataclass(frozen=True)
class OutcomeRow:
    kind: str  # "horizon" or "first_touch"
    horizon: int
    fill_status: str  # "filled" or "unfilled_gap"
    entry_session: date | None
    entry_price: Decimal | None
    exit_session: date | None
    net_return: Decimal | None
    mfe: Decimal | None
    mae: Decimal | None
    touch_result: str | None  # target | stop | none_in_window | unresolved | unfilled
    touch_session: date | None


def decide_entry(
    signal_close: Decimal, first_forward: Bar
) -> tuple[str, Decimal | None] | None:
    """Next-open decision: ``(fill_status, entry_price)``, or ``None`` while pending.

    A zero or negative open is not evidence of a price, so the decision stays
    pending and carries no return (the caller records a diagnostic). An open
    more than GAP_CAP above the signal close is unfilled.
    """
    if first_forward.open <= 0:
        return None
    if first_forward.open > signal_close * (Decimal(1) + GAP_CAP):
        return ("unfilled_gap", None)
    return ("filled", first_forward.open)


def label(
    signal_close: Decimal,
    forward: Sequence[Bar],
    decision: tuple[str, Decimal | None] | None = None,
) -> list[OutcomeRow]:
    """Outcome rows for every horizon whose settled bars are all present.

    ``decision`` is the stored next-open entry decision. When it is given, the
    entry is taken from it and the bars are not re-read for the entry, so a later
    revision of the entry bar cannot change a recorded entry. Without a stored
    decision the entry is decided from ``forward[0]``; a pending entry yields no rows.
    """
    rows: list[OutcomeRow] = []
    if not forward:
        return rows
    if decision is None:
        decision = decide_entry(signal_close, forward[0])
        if decision is None:
            return rows
    fill_status, entry = decision
    for horizon in HORIZONS:
        if len(forward) < horizon:
            continue
        window = forward[:horizon]
        if entry is None:
            rows.append(
                OutcomeRow(
                    "horizon",
                    horizon,
                    fill_status,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
            continue
        exit_bar = window[-1]
        net = exit_bar.close / entry - Decimal(1) - ROUND_TRIP_COST
        mfe = max(bar.high for bar in window) / entry - Decimal(1)
        mae = min(bar.low for bar in window) / entry - Decimal(1)
        rows.append(
            OutcomeRow(
                "horizon",
                horizon,
                fill_status,
                forward[0].session,
                entry,
                exit_bar.session,
                net,
                mfe,
                mae,
                None,
                None,
            )
        )
    if len(forward) >= TOUCH_WINDOW:
        rows.append(_first_touch(entry, forward[:TOUCH_WINDOW]))
    return rows


def _first_touch(entry: Decimal | None, window: Sequence[Bar]) -> OutcomeRow:
    if entry is None:
        return OutcomeRow(
            "first_touch",
            TOUCH_WINDOW,
            "unfilled_gap",
            None,
            None,
            None,
            None,
            None,
            None,
            "unfilled",
            None,
        )
    target = entry * (Decimal(1) + TARGET_RETURN)
    stop = entry * (Decimal(1) + STOP_RETURN)
    mfe = max(bar.high for bar in window) / entry - Decimal(1)
    mae = min(bar.low for bar in window) / entry - Decimal(1)
    result = "none_in_window"
    touch_session: date | None = None
    for bar in window:
        hit_target = bar.high >= target
        hit_stop = bar.low <= stop
        if hit_target and hit_stop:
            result, touch_session = "unresolved", bar.session
            break
        if hit_target:
            result, touch_session = "target", bar.session
            break
        if hit_stop:
            result, touch_session = "stop", bar.session
            break
    return OutcomeRow(
        "first_touch",
        TOUCH_WINDOW,
        "filled",
        window[0].session,
        entry,
        window[-1].session,
        None,
        mfe,
        mae,
        result,
        touch_session,
    )

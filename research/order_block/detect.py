"""Order blocks, their context flags and the matched control zones (hk 8862).

Rule ``ob-v1`` mirrors the board's implementation (factortrail ``chart_ob.go``,
hk 8861): a bullish block is a bearish candle ``a`` whose body is engulfed by the
next candle ``b``; the engulf is judged by the close, ``b.close > a.open`` and
``b.open <= a.close + tol``, with ``tol = max(2 ticks, 0.05% of a.close)``. The
bearish block is the mirror. The box is ``a``'s body, the stop is ``a``'s wick end,
and the box is fixed when ``b`` closes. Everything here works in the trade's own
direction ("long space"): a bearish block is mirrored by ``p -> -p`` so one set of
rules serves both. A candidate reads only bars up to and including ``b`` and
pivots confirmed by then (``idx <= a_index - 1``).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np

from research.fib_reaction.bars import BarSeries
from research.fib_reaction.legs import pivot_flags, wilder_atr

from . import config as C


@dataclass(frozen=True)
class Candidate:
    """One trade set-up in long space. ``kind`` is ``E`` (order block) or ``C`` (control)."""

    symbol: str
    tf: str
    kind: str
    sign: int  # +1 bullish block / long, -1 bearish block / short
    box_i: int  # the box candle ``a``
    formed_i: int  # the engulfing candle ``b``
    formed_t: int  # epoch seconds: the box is known from here, orders rest from here
    seg_end: int
    top: float
    mid: float
    bottom: float
    stop: float
    t1: float
    atr: float
    swept: bool  # base block context flag (also carried by its control)
    at_channel: bool
    anchor: str  # leg id: the confirmed swing the set-up hangs on
    week: str

    @property
    def planned_average(self) -> float:
        w = dict(C.LADDER)
        return w["top"] * self.top + w["mid"] * self.mid + w["bottom"] * self.bottom

    @property
    def risk(self) -> float:
        return self.planned_average - self.stop


# ------------------------------------------------------------------ pivots
class Pivots:
    """Confirmed strict 2/2 pivots of every segment, ATR, and segment starts."""

    def __init__(self, series: BarSeries):
        n = len(series)
        self.seg_start = np.full(n, -1, dtype=np.int64)
        self.seg_end = np.full(n, -1, dtype=np.int64)
        self.atr = np.full(n, np.nan)
        hi_i: list[np.ndarray] = []
        lo_i: list[np.ndarray] = []
        self.counts: Counter = Counter()
        for a, b in series.segments():
            self.seg_start[a:b] = a
            self.seg_end[a:b] = b
            h, lo, c = series.h[a:b], series.lo[a:b], series.c[a:b]
            self.atr[a:b] = wilder_atr(h, lo, c, C.ATR_PERIOD)
            ph, pl = pivot_flags(h, lo, C.PIVOT_K)
            both = ph & pl
            self.counts["outside_bar_pivots_skipped"] += int(both.sum())
            ph, pl = ph & ~both, pl & ~both
            hi_i.append(a + np.flatnonzero(ph))
            lo_i.append(a + np.flatnonzero(pl))
        cat = lambda xs: (  # noqa: E731
            np.concatenate(xs).astype(np.int64) if xs else np.zeros(0, np.int64)
        )
        self.hi_idx, self.lo_idx = cat(hi_i), cat(lo_i)
        self.hi_px, self.lo_px = series.h[self.hi_idx], series.lo[self.lo_idx]

    def _latest(self, high: bool, bound: int, seg_a: int) -> tuple[int, float] | None:
        idx, px = (self.hi_idx, self.hi_px) if high else (self.lo_idx, self.lo_px)
        j = int(np.searchsorted(idx, bound, side="right")) - 1
        if j < 0 or idx[j] < seg_a:
            return None
        return int(idx[j]), float(px[j])

    def swing(
        self, sign: int, side: str, bound: int, seg_a: int
    ) -> tuple[int, float] | None:
        """Latest confirmed swing with ``idx <= bound`` in the trade's direction.

        ``side`` is ``target`` (a long-space high: the next liquidity) or ``sweep``
        (a long-space low: what the box candle may have swept). Price is long space.
        """

        high = (side == "target") == (sign > 0)
        got = self._latest(high, bound, seg_a)
        if got is None:
            return None
        return got[0], sign * got[1]

    def window(self, lo_i: int, hi_i: int) -> list[tuple[int, bool, float]]:
        """All pivots with ``lo_i <= idx <= hi_i`` as ``(idx, is_high, price)``."""

        out: list[tuple[int, bool, float]] = []
        for high, idx, px in (
            (True, self.hi_idx, self.hi_px),
            (False, self.lo_idx, self.lo_px),
        ):
            a = int(np.searchsorted(idx, lo_i, side="left"))
            b = int(np.searchsorted(idx, hi_i, side="right"))
            out += [(int(idx[k]), high, float(px[k])) for k in range(a, b)]
        out.sort()
        return out


# --------------------------------------------------------------- engulfing
def tolerance(symbol: str, close: float) -> float:
    return max(C.TOL_TICKS * C.TICKS[symbol], C.TOL_PCT * abs(close))


def engulf_sign(symbol: str, oa: float, ca: float, ob: float, cb: float) -> int:
    """+1 bullish block, -1 bearish block, 0 none (close-only engulf with tolerance)."""

    tol = tolerance(symbol, ca)
    if ca < oa and cb > ob and cb > oa and ob <= ca + tol:
        return 1
    if ca > oa and cb < ob and cb < oa and ob >= ca - tol:
        return -1
    return 0


# ----------------------------------------------------------- channel-v1
@dataclass(frozen=True)
class Line:
    idx0: int
    p0: float
    slope: float

    def at(self, idx: int) -> float:
        return self.p0 + self.slope * (idx - self.idx0)


@dataclass(frozen=True)
class Channel:
    upper: Line
    lower: Line
    last: int


def _extreme(
    items: list[tuple[int, float]], after: int, before: int, highest: bool
) -> tuple[int, float] | None:
    best: tuple[int, float] | None = None
    for idx, px in items:
        if idx <= after or idx >= before:
            continue
        if (
            best is None
            or (highest and px >= best[1])
            or (not highest and px <= best[1])
        ):
            best = (idx, px)  # a tie takes the later pivot
    return best


def channel_v1(pivots: list[tuple[int, bool, float]]) -> Channel | None:
    """Rule channel-v1 (factortrail ``chart_lines.go``, hk 8842), pure.

    A. the two latest highs h1, h2 with different prices: the upper line runs through
       them; the lower line is parallel through the lowest low strictly between.
    B. the two latest lows l1, l2 with l2 above l1: the lower line runs through them;
       the upper line is parallel through the highest high strictly between.
    Both: the one with the newer latest pivot wins; a tie takes A.
    """

    highs = sorted({(i, p) for i, h, p in pivots if h})
    lows = sorted({(i, p) for i, h, p in pivots if not h})
    cands: list[Channel] = []
    if len(highs) >= 2:
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if p1 != p2:
            low = _extreme(lows, i1, i2, False)
            if low is not None:
                slope = (p2 - p1) / (i2 - i1)
                cands.append(
                    Channel(Line(i1, p1, slope), Line(low[0], low[1], slope), i2)
                )
    if len(lows) >= 2:
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if p2 > p1:
            high = _extreme(highs, i1, i2, True)
            if high is not None:
                slope = (p2 - p1) / (i2 - i1)
                cands.append(
                    Channel(Line(high[0], high[1], slope), Line(i1, p1, slope), i2)
                )
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    a, b = cands
    return b if b.last > a.last else a


# --------------------------------------------------------------- candidates
def _week(epoch_s: int) -> str:
    iso = datetime.fromtimestamp(epoch_s, UTC).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def block_flags(series: BarSeries) -> np.ndarray:
    """``+1/-1/0`` per bar ``i``: does bar ``i + 1`` engulf bar ``i``?"""

    n = len(series)
    out = np.zeros(n, dtype=np.int8)
    if n < 2:
        return out
    oa, ca = series.o[:-1], series.c[:-1]
    ob, cb = series.o[1:], series.c[1:]
    tol = np.maximum(C.TOL_TICKS * C.TICKS[series.symbol], C.TOL_PCT * np.abs(ca))
    with np.errstate(invalid="ignore"):
        bull = (ca < oa) & (cb > ob) & (cb > oa) & (ob <= ca + tol)
        bear = (ca > oa) & (cb < ob) & (cb < oa) & (ob >= ca - tol)
    both = series.ok[:-1] & series.ok[1:]
    out[:-1] = np.where(both & bull, 1, np.where(both & bear, -1, 0))
    return out


def find_candidates(
    series: BarSeries, piv: Pivots | None = None
) -> tuple[list[Candidate], list[Candidate], Counter]:
    """Every order block of the window as ``E`` candidates, plus their matched ``C``.

    Candidates whose life (``EXPIRY_BARS`` bars after the engulfing bar) does not fit
    in the segment are cut before anything about the outcome is read.
    """

    piv = piv or Pivots(series)
    flags = block_flags(series)
    skips: Counter = Counter(piv.counts)
    e_list: list[Candidate] = []
    c_list: list[Candidate] = []
    for b in np.flatnonzero(flags):
        b = int(b)
        sign = int(flags[b])
        f = b + 1
        formed_t = series.end(f)
        if formed_t < series.window_start:
            continue
        skips["blocks"] += 1
        seg_a = int(piv.seg_start[b])
        seg_end = int(piv.seg_end[f])
        if f + C.EXPIRY_BARS >= seg_end:
            skips["E/cut"] += 1
            skips["C/cut"] += 1
            continue
        atr = float(piv.atr[f])
        if not np.isfinite(atr) or atr <= 0:
            skips["E/no_atr"] += 1
            skips["C/no_atr"] += 1
            continue
        oa, ca = float(series.o[b]), float(series.c[b])
        if sign > 0:
            top, bottom, stop = oa, ca, float(series.lo[b])
        else:
            top, bottom, stop = -oa, -ca, -float(series.h[b])
        mid = (top + bottom) / 2.0
        close_f = sign * float(series.c[f])
        sweep = piv.swing(sign, "sweep", b - 1, seg_a)
        target = piv.swing(sign, "target", b - 1, seg_a)
        swept = False
        if sweep is not None:
            low_b = sign * float(series.lo[b] if sign > 0 else series.h[b])
            swept = low_b < sweep[1] and close_f > sweep[1]
        at_channel = _at_channel(series, piv, sign, b, f, seg_a)
        anchor = (
            f"{series.symbol}:{series.tf}:{sign}:{sweep[0]}"
            if sweep is not None
            else f"{series.symbol}:{series.tf}:{sign}:none:{b}"
        )
        base = {
            "symbol": series.symbol,
            "tf": series.tf,
            "sign": sign,
            "box_i": b,
            "formed_i": f,
            "formed_t": formed_t,
            "seg_end": seg_end,
            "atr": atr,
            "swept": swept,
            "at_channel": at_channel,
            "anchor": anchor,
            "week": _week(formed_t),
        }
        _make("E", base, top, mid, bottom, stop, target, None, skips, e_list)
        # control: the same box translated so that its wick end sits on the most
        # recent confirmed swing low; refused where an engulf forms at that swing
        if sweep is None:
            skips["C/no_swing_low"] += 1
            continue
        if _swing_is_block(series, sign, sweep[0]):
            skips["C/control_is_engulf"] += 1
            continue
        delta = sweep[1] - stop
        _make(
            "C",
            base,
            top + delta,
            mid + delta,
            bottom + delta,
            sweep[1],
            target,
            close_f,
            skips,
            c_list,
        )
    return e_list, c_list, skips


def _make(kind, base, top, mid, bottom, stop, target, close_f, skips, out) -> None:
    if close_f is not None and not top < close_f:
        skips[f"{kind}/control_not_below_price"] += 1
        return
    if target is None:
        skips[f"{kind}/no_target"] += 1
        return
    if not target[1] > top:
        skips[f"{kind}/target_not_above_box"] += 1
        return
    cand = Candidate(
        kind=kind,
        top=top,
        mid=mid,
        bottom=bottom,
        stop=stop,
        t1=target[1],
        **base,
    )
    if cand.risk < C.MIN_RISK_ATR * base["atr"]:
        skips[f"{kind}/risk_too_small"] += 1
        return
    skips[f"{kind}/candidate"] += 1
    out.append(cand)


def _swing_is_block(series: BarSeries, sign: int, idx: int) -> bool:
    """Does an order block of this direction form at the swing bar and the next one?"""

    if idx + 1 >= len(series) or not (series.ok[idx] and series.ok[idx + 1]):
        return False
    return (
        engulf_sign(
            series.symbol,
            float(series.o[idx]),
            float(series.c[idx]),
            float(series.o[idx + 1]),
            float(series.c[idx + 1]),
        )
        == sign
    )


def _at_channel(
    series: BarSeries, piv: Pivots, sign: int, b: int, f: int, seg_a: int
) -> bool:
    pts = piv.window(max(seg_a, f - C.CHANNEL_WINDOW_BARS), b - 1)
    ch = channel_v1(pts)
    if ch is None:
        return False
    line = ch.lower if sign > 0 else ch.upper
    at = line.at(f)
    lo_box = min(float(series.o[b]), float(series.c[b]))
    hi_box = max(float(series.o[b]), float(series.c[b]))
    return lo_box <= at <= hi_box

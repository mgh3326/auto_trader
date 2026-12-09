"""Resting-limit fill behaviour on UNSEALED recordings (hk 8591).

A buy limit ``d`` bp below the best bid rests for ``life_s`` seconds and is
replayed by hk 6024's ``MarketReplay`` (its arrival, through and queue fill
rules, gap and clock-rewind handling), unchanged. Two things are ours:

* ``LevelReplay._open`` prices the order (hk 6024's four strategies are about
  15-minute orders at the touch);
* ``order_life`` rebinds the module constant ``ORDER_LIFE_S`` for the duration
  of one run, so the order lives ``life_s`` instead of 15 minutes. The frozen
  file is not edited and its pinned hash is unchanged.

"Reach" is a recorded trade at or below the limit after the order arrived. It
is what a 1-minute bar low would show, and it is NOT a fill: the replay fills
only by the three hk 6024 rules (taker sweep, through trade, queue excess).
Every recording read goes through ``sealed.guarded_iter_market`` so a day from
hk 6024's sealed window can never be opened.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from statistics import median

from research.btc_1205_replay.fetch import Bar
from research.btc_1205_replay.sealed import guarded_iter_market, unsealed_days
from research.upbit_book_replay import replay as frozen
from research.upbit_book_replay.records import NS, Book, Trade, day_path
from research.upbit_book_replay.replay import Episode, MarketReplay, Order
from research.upbit_book_replay.ticks import tick_at

MARKET = "KRW-BTC"
DIST_BP = (0, 10, 25, 50, 100, 200, 300, 500)
SIZE_KRW = 1_000_000
FEE = Decimal("0.0005")  # per side, PREREG §4
PREFIX = "lvl"
EXCLUDING_FLAGS = frozenset({"gap", "clock_rewind", "unfinished"})


@contextmanager
def order_life(seconds: int) -> Iterator[None]:
    """Rebind hk 6024's order-life constant for one run, then restore it."""
    old = frozen.ORDER_LIFE_S
    frozen.ORDER_LIFE_S = seconds
    try:
        yield
    finally:
        frozen.ORDER_LIFE_S = old


def strategy_name(bp: int) -> str:
    return f"{PREFIX}{bp}"


def limit_price(bid: Decimal, bp: int) -> Decimal:
    """``bp`` basis points below ``bid``, rounded down to the KRW price grid."""
    raw = bid * (Decimal(10000 - bp) / Decimal(10000))
    tick = tick_at(raw)
    return (raw / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


class LevelReplay(MarketReplay):
    def __init__(
        self,
        market: str,
        decision_times: list[int],
        *,
        size_krw: int = SIZE_KRW,
        dist_bp: tuple[int, ...] = DIST_BP,
        **kw,  # noqa: ANN003
    ) -> None:
        super().__init__(
            market,
            decision_times,
            strategies=tuple(strategy_name(bp) for bp in dist_bp),
            sizes_krw=(size_krw,),
            sides=("buy",),
            **kw,
        )
        #: id(order) -> first recorded trade time at or below the limit, after arrival
        self.reach: dict[int, int] = {}
        #: id(order) -> lowest recorded trade price after arrival and before expiry
        self.low: dict[int, Decimal] = {}
        #: every order from arrival to expiry, whether or not the frozen replay still
        #: rests it: reach is a property of the recorded trade stream, not of our fill
        self._tracked: list[Order] = []

    def _open(self, ep: Episode, b: Book) -> None:
        if not ep.strategy.startswith(PREFIX):
            super()._open(ep, b)
            return
        bp = int(ep.strategy[len(PREFIX) :])
        tau = ep.tau
        o = Order(
            "buy",
            limit_price(b.bid, bp),
            ep.qty,
            tau + frozen.ARRIVAL_S * NS,
            tau + frozen.ORDER_LIFE_S * NS,
            "passive",
        )
        ep.orders.append(o)
        self._pending.append((ep, o))

    def _arrive(self, ep: Episode, o: Order, depth: tuple, at: int) -> None:
        super()._arrive(ep, o, depth, at)
        if o.side == "buy":
            self._tracked.append(o)

    def _on_trade(self, t: Trade) -> None:
        if not t.snapshot and not self._in_gap:
            self._tracked = [o for o in self._tracked if t.at < o.expiry]
            for o in self._tracked:
                if o.state == "void_gap":
                    continue
                if t.price < self.low.get(id(o), t.price + 1):
                    self.low[id(o)] = t.price
                if t.price <= o.limit and id(o) not in self.reach:
                    self.reach[id(o)] = t.at
        super()._on_trade(t)


@dataclass(frozen=True)
class EpisodeResult:
    tau: int
    bp: int
    limit: Decimal
    qty: Decimal
    bid_at_tau: Decimal
    ask_at_tau: Decimal
    queue_ahead: Decimal | None
    reach_s: float | None
    min_trade_px: Decimal | None
    fills: tuple[
        tuple[float, Decimal, Decimal, str], ...
    ]  # (s after tau, qty, price, source)
    flags: frozenset[str]

    @property
    def reach_kind(self) -> str | None:
        """``through`` (a trade strictly below the limit), ``touch`` (lowest trade
        exactly at the limit) or None (never reached)."""
        if self.reach_s is None or self.min_trade_px is None:
            return None
        return "through" if self.min_trade_px < self.limit else "touch"

    @property
    def filled(self) -> Decimal:
        return sum((q for _, q, _, _ in self.fills), Decimal(0))

    def filled_by(self, seconds: float) -> Decimal:
        return sum((q for s, q, _, _ in self.fills if s <= seconds), Decimal(0))

    @property
    def first_fill_s(self) -> float | None:
        return min((s for s, _, _, _ in self.fills), default=None)

    @property
    def avg_price(self) -> Decimal | None:
        q = self.filled
        if q <= 0:
            return None
        return sum((qq * p for _, qq, p, _ in self.fills), Decimal(0)) / q


def results_of(replay: LevelReplay) -> list[EpisodeResult]:
    out = []
    for ep in replay.episodes:
        d = ep.decision
        if not d.valid or not ep.orders:
            continue
        o = ep.orders[0]
        out.append(
            EpisodeResult(
                tau=ep.tau,
                bp=int(ep.strategy[len(PREFIX) :]),
                limit=o.limit,
                qty=ep.qty,
                bid_at_tau=d.bid,  # type: ignore[arg-type]
                ask_at_tau=d.ask,  # type: ignore[arg-type]
                queue_ahead=o.queue_ahead,
                reach_s=(replay.reach[id(o)] - ep.tau) / NS
                if id(o) in replay.reach
                else None,
                min_trade_px=replay.low.get(id(o)),
                fills=tuple(
                    ((f.at - ep.tau) / NS, f.qty, f.price, f.source) for f in o.fills
                ),
                flags=frozenset(ep.flags)
                | ({"unsent"} if o.state in ("unsent", "void_gap") else set()),
            )
        )
    return out


def decision_grid(first: date, last: date, step_s: int) -> list[int]:
    start = (
        int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp()) * NS
    )
    end = (
        int(datetime(last.year, last.month, last.day, tzinfo=UTC).timestamp()) * NS
        + 86400 * NS
    )
    return list(range(start, end, step_s * NS))


def recording_hashes(root: Path, market: str, days: list[date]) -> dict[str, str]:
    """sha256 of each (already approved, unsealed) recorder file the run read."""
    out = {}
    for d in days:
        p = day_path(root, d, market)
        if p is not None:
            out[d.isoformat()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def run(
    rec_root: Path,
    *,
    first_day: date,
    last_day: date,
    life_s: int,
    step_s: int,
    market: str = MARKET,
) -> tuple[list[EpisodeResult], dict]:
    """Replay [first_day, last_day] decisions; reads the day before and after as state."""
    days = unsealed_days(first_day - timedelta(days=1), last_day + timedelta(days=1))
    missing: list[str] = []
    with order_life(life_s):
        replay = LevelReplay(market, decision_grid(first_day, last_day, step_s))
        for ev in guarded_iter_market(rec_root, market, days, missing):
            replay.feed(ev)
        replay.finish()
    meta = {
        "market": market,
        "days_read": [d.isoformat() for d in days],
        "recording_sha256": recording_hashes(rec_root, market, days),
        "missing_days": missing,
        "life_s": life_s,
        "step_s": step_s,
        "counts": dict(replay.counts),
        "decisions": len(replay.decisions),
        "decisions_valid": sum(1 for d in replay.decisions if d.valid),
    }
    return results_of(replay), meta


# ----------------------------------------------------------------- aggregation
def taker_half_spread_bp(results: list[EpisodeResult]) -> Decimal:
    """Median half-spread at the decision, from the d=0 episodes' books (bp of mid)."""
    vals = sorted(
        (r.ask_at_tau - r.bid_at_tau) / (r.ask_at_tau + r.bid_at_tau) * Decimal(10000)
        for r in results
        if r.bp == 0
    )
    return vals[len(vals) // 2] if vals else Decimal(0)


def _bar_index(bars: list[Bar]) -> dict[datetime, Bar]:
    return {b.open_utc: b for b in bars}


def after_fill(
    bars: dict[datetime, Bar],
    fill_at: datetime,
    price: Decimal,
    horizons_h: tuple[int, ...] = (1, 24),
) -> dict:
    """Gross/net return and worst further drop from a buy at ``fill_at``/``price``.

    Bars start at the next whole minute after the fill (the fill minute's low
    may precede the fill, so it is left out: the drop is, if anything, understated).
    A horizon with a missing bar is None, not 0.
    """
    start = fill_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
    out: dict = {}
    for h in horizons_h:
        end = fill_at + timedelta(hours=h)
        exit_bar_open = end.replace(second=0, microsecond=0) - timedelta(minutes=1)
        window = [
            bars.get(start + timedelta(minutes=i))
            for i in range(int((exit_bar_open - start).total_seconds() // 60) + 1)
        ]
        if not window or any(b is None for b in window):
            out[f"h{h}"] = None
            continue
        exit_px = window[-1].close  # type: ignore[union-attr]
        low = min(b.low for b in window)  # type: ignore[union-attr]
        out[f"h{h}"] = {
            "gross": exit_px / price - 1,
            "worst_drop": low / price - 1,
            "exit_px": exit_px,
        }
    return out


def aggregate(
    results: list[EpisodeResult],
    bars: list[Bar],
    *,
    life_s: int,
    slip_bp: Decimal,
) -> list[dict]:
    """Per distance: reach, fill, partial, timing and after-fill rows. Excluded episodes are dropped and counted."""
    idx = _bar_index(bars)
    slip = slip_bp / Decimal(10000)
    rows = []
    for bp in DIST_BP:
        mine = [r for r in results if r.bp == bp]
        used = [
            r
            for r in mine
            if not (r.flags & EXCLUDING_FLAGS) and "unsent" not in r.flags
        ]
        n = len(used)
        reached = [r for r in used if r.reach_s is not None and r.reach_s <= life_s]
        filled = [r for r in used if r.filled > 0]
        full = [r for r in used if r.filled >= r.qty]
        partial = [r for r in filled if r.filled < r.qty]
        reach_no_fill = [r for r in reached if r.filled <= 0]
        thr = [r for r in reached if r.reach_kind == "through"]
        tch = [r for r in reached if r.reach_kind == "touch"]
        row: dict = {
            "n_reach_through": len(thr),
            "n_reach_touch_only": len(tch),
            "p_fill_given_through": (len([r for r in thr if r.filled > 0]) / len(thr))
            if thr
            else None,
            "p_full_given_through": (
                len([r for r in thr if r.filled >= r.qty]) / len(thr)
            )
            if thr
            else None,
            "mean_fraction_given_through": float(
                sum(r.filled / r.qty for r in thr) / len(thr)
            )
            if thr
            else None,
            "p_fill_given_touch_only": (
                len([r for r in tch if r.filled > 0]) / len(tch)
            )
            if tch
            else None,
            "mean_fraction_given_touch_only": float(
                sum(r.filled / r.qty for r in tch) / len(tch)
            )
            if tch
            else None,
            "dist_bp": bp,
            "episodes_total": len(mine),
            "episodes_used": n,
            "excluded": len(mine) - n,
            "p_reach": len(reached) / n if n else None,
            "p_fill_any": len(filled) / n if n else None,
            "p_fill_full": len(full) / n if n else None,
            "mean_filled_fraction": float(sum(r.filled / r.qty for r in used) / n)
            if n
            else None,
            "p_fill_given_reach": (
                len([r for r in reached if r.filled > 0]) / len(reached)
            )
            if reached
            else None,
            "p_partial_given_fill": len(partial) / len(filled) if filled else None,
            "mean_filled_fraction_given_reach": float(
                sum(r.filled / r.qty for r in reached) / len(reached)
            )
            if reached
            else None,
            "median_first_fill_s": median(r.first_fill_s for r in filled)
            if filled
            else None,
            "n_reach": len(reached),
            "n_fill": len(filled),
            "n_reach_no_fill": len(reach_no_fill),
            "fill_qty_by_source": _by_source(used),
            "queue_known_share": (
                sum(1 for r in used if r.queue_ahead is not None) / n if n else None
            ),
        }
        # after-fill, per first fill, priced at the quantity-weighted average fill price
        after1, after24, drop1, drop24, n1, n24 = [], [], [], [], 0, 0
        for r in filled:
            tau_dt = datetime.fromtimestamp(r.tau / NS, tz=UTC)
            fill_dt = tau_dt + timedelta(seconds=r.first_fill_s or 0)
            res = after_fill(idx, fill_dt, r.avg_price)  # type: ignore[arg-type]
            for key, gross_l, drop_l in (
                ("h1", after1, drop1),
                ("h24", after24, drop24),
            ):
                v = res.get(key)
                if v is None:
                    continue
                net = (
                    v["gross"] - 2 * FEE - slip
                )  # maker entry: no entry slippage; taker exit
                gross_l.append(net)
                drop_l.append(v["worst_drop"])
            n1 += res.get("h1") is not None
            n24 += res.get("h24") is not None
        # what an immediate taker buy at the same decision would have netted over the same
        # horizon: for filled episodes (selection), and for the unfilled ones (the cost of
        # not being filled; positive = missed gain)
        row["taker_same_tau"] = {
            "filled": _taker_stats(used, idx, slip, filled=True),
            "unfilled": _taker_stats(used, idx, slip, filled=False),
        }
        row.update(
            {
                "after_fill_n_1h": len(after1),
                "after_fill_net_1h_median": float(median(after1)) if after1 else None,
                "after_fill_net_1h_mean": float(sum(after1) / len(after1))
                if after1
                else None,
                "worst_drop_1h_median": float(median(drop1)) if drop1 else None,
                "worst_drop_1h_min": float(min(drop1)) if drop1 else None,
                "after_fill_n_24h": len(after24),
                "after_fill_net_24h_median": float(median(after24))
                if after24
                else None,
                "worst_drop_24h_median": float(median(drop24)) if drop24 else None,
                "worst_drop_24h_min": float(min(drop24)) if drop24 else None,
            }
        )
        rows.append(row)
    return rows


def _taker_stats(
    used: list[EpisodeResult], idx: dict[datetime, Bar], slip: Decimal, *, filled: bool
) -> dict:
    h1, h24 = [], []
    for r in used:
        if (r.filled > 0) != filled:
            continue
        at = datetime.fromtimestamp(r.tau / NS, tz=UTC) + timedelta(
            seconds=frozen.ARRIVAL_S
        )
        res = after_fill(idx, at, r.ask_at_tau)
        for key, lst in (("h1", h1), ("h24", h24)):
            v = res.get(key)
            if v is not None:
                lst.append(v["gross"] - 2 * FEE - 2 * slip)
    return {
        "n_1h": len(h1),
        "mean_net_1h": float(sum(h1) / len(h1)) if h1 else None,
        "n_24h": len(h24),
        "mean_net_24h": float(sum(h24) / len(h24)) if h24 else None,
    }


def _by_source(used: list[EpisodeResult]) -> dict[str, str]:
    total: dict[str, Decimal] = {}
    for r in used:
        for _, q, _, src in r.fills:
            total[src] = total.get(src, Decimal(0)) + q
    return {k: str(v) for k, v in sorted(total.items())}


def taker_benchmark(
    results: list[EpisodeResult], bars: list[Bar], *, slip_bp: Decimal
) -> dict:
    """Immediate taker buy at the decision's ask, same exits and costs, over the same decisions."""
    idx = _bar_index(bars)
    slip = slip_bp / Decimal(10000)
    seen, a1, a24 = set(), [], []
    for r in results:
        if r.bp != 0 or r.tau in seen or (r.flags & EXCLUDING_FLAGS):
            continue
        seen.add(r.tau)
        tau_dt = datetime.fromtimestamp(r.tau / NS, tz=UTC) + timedelta(
            seconds=frozen.ARRIVAL_S
        )
        res = after_fill(idx, tau_dt, r.ask_at_tau)
        for key, lst in (("h1", a1), ("h24", a24)):
            v = res.get(key)
            if v is not None:
                lst.append(v["gross"] - 2 * FEE - 2 * slip)
    return {
        "n_decisions": len(seen),
        "net_1h_median": float(median(a1)) if a1 else None,
        "net_1h_mean": float(sum(a1) / len(a1)) if a1 else None,
        "net_24h_median": float(median(a24)) if a24 else None,
        "n_1h": len(a1),
        "n_24h": len(a24),
    }

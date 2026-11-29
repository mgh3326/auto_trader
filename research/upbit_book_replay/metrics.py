"""Episode metrics, paired comparison and verdict (hk 6024).

FROZEN: the manifest pins this file's sha256. Definitions are in PREREG.md §4-6.

Sign convention: ``s = +1`` for a buy, ``-1`` for a sell. A cost is positive
(paid above / received below the decision mid). Price improvement and markout
are positive when they favour the order.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal

import numpy as np

from research.upbit_book_replay.records import NS
from research.upbit_book_replay.replay import HORIZONS_S, MARKOUT_S, Episode

BP = Decimal(10_000)
CONTROL = "taker_now"
CANDIDATES = ("join_touch", "inside_tick", "wait_then_cross")
PRIMARY_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")
PRIMARY_SIZE_KRW = 1_000_000
PRIMARY_HORIZON_S = 300
FAMILY_SIZE = len(PRIMARY_MARKETS) * len(CANDIDATES)
ALPHA = 0.05
BOOTSTRAP_B = 10_000
SEED = 6024
MIN_PAIRS = 500
MIN_DAYS = 7
MIN_DAY_COVERAGE = 0.5
EXCLUDING_FLAGS = ("gap", "clock_rewind", "unfinished")
IDENTITY_KEYS = frozenset(
    {
        "market",
        "tau",
        "day",
        "hour",
        "side",
        "size_krw",
        "strategy",
        "qty",
        "mid0",
        "spread_bp",
        "inside_fallback",
        "flags",
        "valid",
    }
)


def _f(x: Decimal | None, nd: int = 4) -> str:
    return "" if x is None else str(round(x, nd))


def episode_row(ep: Episode) -> dict[str, object]:
    """One episode as a flat row. Unknown values are empty strings, never 0."""
    d = ep.decision
    s = Decimal(1) if ep.side == "buy" else Decimal(-1)
    m0 = d.mid
    far0 = d.ask if ep.side == "buy" else d.bid
    q = ep.qty
    fills = sorted(ep.fills(), key=lambda f: f.at)
    excluded = sorted(f for f in ep.flags if f in EXCLUDING_FLAGS)
    row: dict[str, object] = {
        "market": ep.market,
        "tau": d.tau,
        "day": _day(d.tau),
        "hour": d.tau // (3600 * NS),
        "side": ep.side,
        "size_krw": ep.size_krw,
        "strategy": ep.strategy,
        "qty": str(q),
        "mid0": str(m0),
        "spread_bp": _f((d.ask - d.bid) / m0 * BP),  # type: ignore[operator]
        "inside_fallback": int(ep.inside_fallback),
        "flags": ";".join(sorted(ep.flags)),
        "valid": int(not excluded),
    }
    for h in HORIZONS_S:
        cut = d.tau + h * NS
        fh = [f for f in fills if f.at < cut]
        filled = sum((f.qty for f in fh), Decimal(0))
        notional = sum((f.qty * f.price for f in fh), Decimal(0))
        row[f"fill_rate_{h}"] = _f(filled / q, 6)
        mark = d.marks.get(h)
        if mark is None or excluded:
            row[f"is_bp_{h}"] = ""
            row[f"nonfill_bp_{h}"] = ""
            continue
        far_h = mark[2] if ep.side == "buy" else mark[1]
        filled_cost = s * (notional - filled * m0)
        nonfill_cost = s * (q - filled) * (far_h - m0)
        row[f"is_bp_{h}"] = _f((filled_cost + nonfill_cost) / (q * m0) * BP)
        row[f"nonfill_bp_{h}"] = _f(nonfill_cost / (q * m0) * BP)
    filled = sum((f.qty for f in fills), Decimal(0))
    notional = sum((f.qty * f.price for f in fills), Decimal(0))
    row["fill_rate"] = _f(filled / q, 6)
    row["full_fill"] = int(filled >= q)
    if filled > 0:
        avg = notional / filled
        row["avg_price"] = _f(avg, 8)
        row["improve_mid_bp"] = _f(s * (m0 - avg) / m0 * BP)
        row["improve_far_bp"] = _f(s * (far0 - avg) / m0 * BP)  # type: ignore[operator]
        row["first_fill_s"] = _f(Decimal(fills[0].at - d.tau) / NS, 3)
    else:
        for k in ("avg_price", "improve_mid_bp", "improve_far_bp", "first_fill_s"):
            row[k] = ""
    for src in ("taker", "through", "queue"):
        row[f"qty_{src}"] = str(
            sum((f.qty for f in fills if f.source == src), Decimal(0))
        )
    row["touched_unfilled"] = int(any(o.touched for o in ep.orders) and filled < q)
    for h in MARKOUT_S:
        num, den = Decimal(0), Decimal(0)
        for f in fills:
            mid = ep.fill_marks.get((f.at, h))
            if mid is None:
                continue
            num += f.qty * s * (mid - f.price) / f.price * BP
            den += f.qty
        row[f"markout_bp_{h}"] = _f(num / den) if den > 0 else ""
    if excluded:
        # An excluded episode was not fully observed: every measured value is
        # unknown, not zero.
        for k in row:
            if k not in IDENTITY_KEYS:
                row[k] = ""
    return row


def _day(tau: int) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(tau // NS, tz=UTC).date().isoformat()


def _num(v: object) -> float | None:
    if v == "" or v is None:
        return None
    return float(v)  # type: ignore[arg-type]


def summarize(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Means per (market, strategy, side, size) over valid episodes."""
    groups: dict[tuple, list[dict[str, object]]] = defaultdict(list)
    for r in rows:
        groups[(r["market"], r["strategy"], r["side"], r["size_krw"])].append(r)
    keys = (
        [f"is_bp_{h}" for h in HORIZONS_S]
        + [f"nonfill_bp_{h}" for h in HORIZONS_S]
        + [f"fill_rate_{h}" for h in HORIZONS_S]
        + [
            "fill_rate",
            "full_fill",
            "improve_mid_bp",
            "improve_far_bp",
            "first_fill_s",
            "touched_unfilled",
        ]
        + [f"markout_bp_{h}" for h in MARKOUT_S]
    )
    out = []
    for (market, strat, side, size), rs in sorted(groups.items()):
        valid = [r for r in rs if r["valid"] == 1]
        rec: dict[str, object] = {
            "market": market,
            "strategy": strat,
            "side": side,
            "size_krw": size,
            "episodes": len(rs),
            "valid": len(valid),
            "inside_fallback_rate": _mean([float(r["inside_fallback"]) for r in valid]),  # type: ignore[arg-type]
        }
        for k in keys:
            vals = [x for x in (_num(r[k]) for r in valid) if x is not None]
            rec[f"mean_{k}"] = _mean(vals)
            rec[f"n_{k}"] = len(vals)
        q = [
            sum(float(r[f"qty_{s}"]) for r in valid)
            for s in ("taker", "through", "queue")
        ]  # type: ignore[arg-type]
        tot = sum(q)
        for s, v in zip(("taker", "through", "queue"), q, strict=True):
            rec[f"share_qty_{s}"] = round(v / tot, 6) if tot > 0 else None
        out.append(rec)
    return out


def _mean(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 6) if vals else None


@dataclass(frozen=True)
class PairSet:
    market: str
    candidate: str
    size_krw: int
    horizon_s: int
    deltas: np.ndarray  # candidate IS - control IS, bp
    clusters: np.ndarray  # UTC hour index per pair
    days: tuple[str, ...]


def pair(
    rows: list[dict[str, object]],
    market: str,
    candidate: str,
    size: int,
    horizon: int,
    days: list[str] | None = None,
) -> PairSet:
    """Paired IS difference on the same (decision, side, size): both legs
    valid with a known IS at ``horizon``; with ``days``, only decisions on
    those UTC days (the covered days, PREREG §5)."""
    key = f"is_bp_{horizon}"
    ctrl: dict[tuple, float] = {}
    cand: dict[tuple, tuple[float, int, str]] = {}
    for r in rows:
        if r["market"] != market or r["size_krw"] != size or r["valid"] != 1:
            continue
        if days is not None and r["day"] not in days:
            continue
        v = _num(r[key])
        if v is None:
            continue
        k = (r["tau"], r["side"])
        if r["strategy"] == CONTROL:
            ctrl[k] = v
        elif r["strategy"] == candidate:
            cand[k] = (v, int(r["hour"]), str(r["day"]))  # type: ignore[call-overload]
    ks = sorted(k for k in cand if k in ctrl)
    deltas = np.array([cand[k][0] - ctrl[k] for k in ks], dtype=float)
    clusters = np.array([cand[k][1] for k in ks], dtype=np.int64)
    days = tuple(sorted({cand[k][2] for k in ks}))
    return PairSet(market, candidate, size, horizon, deltas, clusters, days)


def cluster_bootstrap_ci(
    deltas: np.ndarray,
    clusters: np.ndarray,
    level: float,
    b: int = BOOTSTRAP_B,
    seed: int = SEED,
) -> tuple[float, float, float] | None:
    """Mean and percentile CI, resampling whole UTC-hour clusters (ratio of
    resampled sums to resampled counts)."""
    if deltas.size == 0:
        return None
    ids, inv = np.unique(clusters, return_inverse=True)
    sums = np.bincount(inv, weights=deltas)
    counts = np.bincount(inv).astype(float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, ids.size, size=(b, ids.size))
    means = sums[idx].sum(axis=1) / counts[idx].sum(axis=1)
    lo = float(np.quantile(means, (1 - level) / 2))
    hi = float(np.quantile(means, 1 - (1 - level) / 2))
    return float(deltas.mean()), lo, hi


def covered_days(decisions_by_market: dict[str, list], market: str) -> list[str]:
    """UTC days on which at least MIN_DAY_COVERAGE of the grid's decisions
    were valid for ``market``."""
    per: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for d in decisions_by_market.get(market, []):
        c = per[_day(d.tau)]
        c[0] += 1
        c[1] += int(d.valid)
    return sorted(day for day, (n, v) in per.items() if n and v / n >= MIN_DAY_COVERAGE)


def verdict(ps: PairSet, days_ok: list[str]) -> dict[str, object]:
    """PREREG §6: one family member's verdict at the Bonferroni level."""
    level = 1 - ALPHA / FAMILY_SIZE
    out: dict[str, object] = {
        "market": ps.market,
        "candidate": ps.candidate,
        "size_krw": ps.size_krw,
        "horizon_s": ps.horizon_s,
        "pairs": int(ps.deltas.size),
        "clusters": int(np.unique(ps.clusters).size) if ps.deltas.size else 0,
        "covered_days": len(days_ok),
        "ci_level": round(level, 6),
    }
    ci = cluster_bootstrap_ci(ps.deltas, ps.clusters, level)
    if ci is not None:
        out.update(
            mean_delta_bp=round(ci[0], 4),
            ci_low_bp=round(ci[1], 4),
            ci_high_bp=round(ci[2], 4),
        )
    if ps.deltas.size < MIN_PAIRS or len(days_ok) < MIN_DAYS or ci is None:
        out["verdict"] = "INSUFFICIENT_SAMPLE"
    elif ci[2] < 0:
        out["verdict"] = "PASSIVE_CHEAPER"
    elif ci[1] > 0:
        out["verdict"] = "TAKER_CHEAPER"
    else:
        out["verdict"] = "INCONCLUSIVE"
    return out

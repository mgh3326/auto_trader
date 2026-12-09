"""Four ways to buy the 2026-12-05 KRW-BTC drop, scored on public 1m bars (hk 8591).

Same budget and the same exit for every option. No fill on 2026-12-05 can be
verified (its recordings are in hk 6024's sealed window), so a limit order is
only ever "price reached", never "filled". Each option is scored in three
readings that differ only in how a reached limit becomes a fill:

``reach_full``   every reached limit fills in full at its price (upper bound on
                 fills: optimistic about fills, nothing else changes);
``through_only`` only a reach strictly below the limit fills, a touch at the
                 limit does not (the hk 6024 queue rule's conservative side);
``measured``     a reach fills by the fraction measured on UNSEALED recordings
                 (``level_fill``), separately for through and touch reaches.

The new setup ``SETUP`` is a record of its own (id, version, expiry); it does not
revive, modify or reuse the invalidated plan. hk 8590's ladder rules were not
available, so the rule is the simple one stated in ``SETUP['rule']``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal

from research.btc_1205_replay.fetch import Bar
from research.upbit_book_replay.ticks import tick_at

KST = timezone(timedelta(hours=9))
BUDGET = Decimal(1_000_000)
FEE = Decimal("0.0005")  # per side
T0 = datetime(2026, 12, 5, 19, 45, tzinfo=KST)
ARMED_FROM = datetime(2026, 12, 5, 12, 0, tzinfo=KST)  # first bar fetched
LIFE = timedelta(hours=24)

SETUP = {
    "id": "setup-8591-btc-1205-ladder",
    "version": 1,
    "market": "KRW-BTC",
    "side": "buy",
    "issued_at_kst": "2026-12-05 19:45",
    "expires_at_kst": "2026-12-06 19:45",
    "budget_krw": "1000000",
    "relation_to_old_plan": "새 기록. 기존 plan(v34..v52)을 되살리거나 수정하지 않음",
    "rule": (
        "T0=19:45 KST에 확정된 15분봉만 사용. S1=12:00 이후 확정 15분봉 저가의 최저, "
        "ATR=직전 확정 15분봉 14개의 true range 평균, S2=S1-ATR, S3=S1-2*ATR(호가 단위 내림). "
        "예산 1/3씩 지정가 매수, 만기까지 유지, 취소 후 재주문 없음. "
        "(hk 8590 지지 분할 규칙은 이 시점에 없어 위 단순 규칙을 씀)"
    ),
}


def floor_tick(px: Decimal) -> Decimal:
    tick = tick_at(px)
    return (px / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def index(bars: list[Bar]) -> dict[datetime, Bar]:
    return {b.open_utc: b for b in bars}


def confirmed_before(bars: list[Bar], unit: int, at: datetime) -> list[Bar]:
    return [b for b in bars if b.open_utc + timedelta(minutes=unit) <= at]


def true_range(bar: Bar, prev_close: Decimal | None) -> Decimal:
    if prev_close is None:
        return bar.high - bar.low
    return max(
        bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close)
    )


def atr(bars: list[Bar], n: int = 14) -> Decimal:
    if len(bars) < n + 1:
        raise ValueError("not enough confirmed bars for the ATR")
    seg = bars[-(n + 1) :]
    trs = [true_range(seg[i], seg[i - 1].close) for i in range(1, len(seg))]
    return sum(trs, Decimal(0)) / n


def ladder_levels(bars_15m: list[Bar], t0: datetime = T0, n: int = 3) -> list[Decimal]:
    seen = confirmed_before(bars_15m, 15, t0)
    armed = [b for b in seen if b.open_utc >= ARMED_FROM.astimezone(UTC)]
    s1 = min(b.low for b in armed)
    a = atr(seen)
    return [floor_tick(s1 - a * k) for k in range(n)]


def recovery_and_retest(bars_15m: list[Bar], t0: datetime = T0) -> dict:
    """First confirmed 15m close above the previous 15m bar's high after ``t0``
    (the recovery), then the next confirmed 15m bar: the retest holds when its
    low stays at or above the recovery bar's open."""
    after = [b for b in bars_15m if b.open_utc >= t0.astimezone(UTC)]
    for i in range(1, len(after) - 1):
        prev, bar, nxt = after[i - 1], after[i], after[i + 1]
        if bar.close > prev.high:
            return {
                "recovery_bar_open": bar.open_utc,
                "recovery_confirmed_at": bar.open_utc + timedelta(minutes=15),
                "recovery_close": bar.close,
                "retest_bar_open": nxt.open_utc,
                "retest_confirmed_at": nxt.open_utc + timedelta(minutes=15),
                "retest_close": nxt.close,
                "retest_low": nxt.low,
                "retest_held": nxt.low >= bar.open,
            }
    return {}


@dataclass
class Tranche:
    name: str
    notional: Decimal
    kind: str  # limit | taker
    level: Decimal | None = None
    decided_at: datetime | None = None  # taker: bar-close decision time
    reach: str = "not_reached"  # through | touch | not_reached   (limit only)
    reach_at: datetime | None = None  # first bar of the ``reach`` category
    touch_at: datetime | None = None  # first bar whose low <= level
    through_at: datetime | None = None  # first bar whose low < level
    fill_at: datetime | None = None
    fill_px: Decimal | None = None
    note: str = ""


def scan_limit(bars_1m: list[Bar], tr: Tranche, start: datetime, end: datetime) -> None:
    """Scan every 1m bar in [start, end) for the first touch (low <= level) and the first
    strict crossing (low < level); a bar low is a recorded trade price, never a fill.
    ``reach`` is ``through`` if any bar crossed strictly, else ``touch``; ``reach_at`` is
    the first bar of that category."""
    assert tr.level is not None
    lo, hi = start.astimezone(UTC), end.astimezone(UTC)
    for b in bars_1m:
        if b.open_utc < lo or b.open_utc >= hi:
            continue
        if tr.touch_at is None and b.low <= tr.level:
            tr.touch_at = b.open_utc
        if b.low < tr.level:
            tr.through_at = b.open_utc
            break
    if tr.through_at is not None:
        tr.reach, tr.reach_at = "through", tr.through_at
    elif tr.touch_at is not None:
        tr.reach, tr.reach_at = "touch", tr.touch_at


def set_taker(bars: dict[datetime, Bar], tr: Tranche, slip: Decimal) -> None:
    assert tr.decided_at is not None
    nxt = bars.get(tr.decided_at.astimezone(UTC))
    if nxt is None:
        tr.note = "다음 1분봉 없음"
        return
    tr.fill_at = tr.decided_at.astimezone(UTC)
    tr.fill_px = nxt.open * (1 + slip)


def tranches_for(
    option: str,
    bars_1m: list[Bar],
    bars_15m: list[Bar],
    slip: Decimal,
) -> list[Tranche]:
    idx = index(bars_1m)
    end = T0 + LIFE
    if option == "cash":
        return []
    if option == "immediate":
        t = Tranche("T0 즉시 테이커", BUDGET, "taker", decided_at=T0)
        set_taker(idx, t, slip)
        return [t]
    if option == "ladder":
        levels = ladder_levels(bars_15m)
        out = [
            Tranche(f"S{i + 1}", BUDGET / 3, "limit", level=lv)
            for i, lv in enumerate(levels)
        ]
        for t in out:
            scan_limit(bars_1m, t, T0, end)
        return out
    if option in ("recover_retest", "combo"):
        rr = recovery_and_retest(bars_15m)
        out: list[Tranche] = []
        if option == "combo":
            levels = ladder_levels(bars_15m)[:2]
            for i, lv in enumerate(levels):
                t = Tranche(f"S{i + 1}", BUDGET / 4, "limit", level=lv)
                scan_limit(bars_1m, t, T0, end)
                out.append(t)
        if not rr:
            return out
        share = BUDGET / 2
        rec = Tranche(
            "회복 확정 테이커", share, "taker", decided_at=rr["recovery_confirmed_at"]
        )
        set_taker(idx, rec, slip)
        out.append(rec)
        if option == "recover_retest":
            ret = Tranche(
                "되눌림 확정 테이커",
                share,
                "taker",
                decided_at=rr["retest_confirmed_at"],
            )
            if rr["retest_held"]:
                set_taker(idx, ret, slip)
            else:
                ret.note = "되눌림 유지 실패 → 현금"
            out.append(ret)
        return out
    raise ValueError(option)


READINGS = ("reach_full", "through_only", "measured")


def fill_fraction(tr: Tranche, reading: str, conv: dict[str, Decimal]) -> Decimal:
    if tr.kind == "taker":
        return Decimal(1) if tr.fill_px is not None else Decimal(0)
    if tr.reach == "not_reached":
        return Decimal(0)
    if reading == "reach_full":
        return Decimal(1)
    if reading == "through_only":
        return Decimal(1) if tr.reach == "through" else Decimal(0)
    return conv[tr.reach]


def limit_fill_at(tr: Tranche, reading: str) -> datetime | None:
    """When a reached limit is assumed to fill: ``reach_full`` at the first touch,
    ``through_only`` at the first strict crossing, ``measured`` at the first bar of the
    category whose measured conversion is applied."""
    if reading == "reach_full":
        return tr.touch_at
    if reading == "through_only":
        return tr.through_at
    return tr.reach_at


def _entered(fill: tuple, end: datetime, closed_by: datetime) -> bool:
    """Entry known at the exit: a taker at its decision time, a limit only once the candle
    that crossed it had closed."""
    at, _, _, tr = fill
    if tr.kind == "taker":
        return at <= end
    return at + timedelta(minutes=1) <= closed_by


def evaluate(
    option: str,
    tranches: list[Tranche],
    bars_1m: list[Bar],
    reading: str,
    conv: dict[str, Decimal],
    slip: Decimal,
    horizons_h: tuple[int, ...] = (1, 24),
) -> dict:
    """P&L of one option under one reading. Exit: sell taker at the close of the last 1m
    bar closed by (first fill time + H), for every tranche; fills use the limit price."""
    idx = index(bars_1m)
    fills = []
    for tr in tranches:
        f = fill_fraction(tr, reading, conv)
        if f <= 0:
            continue
        at = tr.fill_at if tr.kind == "taker" else limit_fill_at(tr, reading)
        px = tr.fill_px if tr.kind == "taker" else tr.level
        if at is None or px is None:
            continue
        fills.append((at, px, tr.notional * f, tr))
    budget_unfilled = BUDGET - sum((n for _, _, n, _ in fills), Decimal(0))
    out: dict = {
        "option": option,
        "reading": reading,
        "tranches": len(tranches),
        "filled_notional": str(sum((n for _, _, n, _ in fills), Decimal(0))),
        "unfilled_budget": str(budget_unfilled),
        "fill_rate": float(sum((n for _, _, n, _ in fills), Decimal(0)) / BUDGET),
        "limit_reach": {
            t.name: {
                "level": str(t.level),
                "reach": t.reach,
                "reach_at_kst": t.reach_at.astimezone(KST).strftime("%m-%d %H:%M")
                if t.reach_at
                else None,
            }
            for t in tranches
            if t.kind == "limit"
        },
    }
    if not fills:
        out["first_fill_kst"] = None
        for h in horizons_h:
            out[f"h{h}"] = {
                "pnl_krw": "0",
                "pnl_pct_of_budget": 0.0,
                "note": "체결 없음(현금)",
            }
        return out
    first_at = min(a for a, _, _, _ in fills)
    first_px = next(p for a, p, _, _ in fills if a == first_at)
    out["first_fill_kst"] = first_at.astimezone(KST).strftime("%m-%d %H:%M")
    for h in horizons_h:
        end = first_at + timedelta(hours=h)
        exit_open = end.replace(second=0, microsecond=0) - timedelta(minutes=1)
        exit_bar = idx.get(exit_open)
        start = first_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
        window = []
        t = start
        while t <= exit_open:
            window.append(idx.get(t))
            t += timedelta(minutes=1)
        if exit_bar is None or not window or any(b is None for b in window):
            out[f"h{h}"] = {"pnl_krw": None, "note": "UNKNOWN: 출구 구간 1분봉 결손"}
            continue
        exit_px = exit_bar.close * (1 - slip)
        # only tranches bought by the exit time are sold; later ones are pending at this horizon
        # a limit crossing is dated by its candle's open, and the crossing may come late in
        # that candle: it counts only if the candle had closed by the exit, like the exit price
        closed_by = end.replace(second=0, microsecond=0)

        flags = [_entered(f, end, closed_by) for f in fills]
        held = [f for f, ok in zip(fills, flags, strict=True) if ok]
        pending = sum(
            (f[2] for f, ok in zip(fills, flags, strict=True) if not ok), Decimal(0)
        )
        held_notional = sum((n for _, _, n, _ in held), Decimal(0))
        pnl = Decimal(0)
        for _, px, notional, _ in held:
            qty = notional / px
            pnl += qty * exit_px * (1 - FEE) - notional * (1 + FEE)
        low = min(b.low for b in window)  # type: ignore[union-attr]
        out[f"h{h}"] = {
            "pnl_krw": str(pnl.quantize(Decimal("1"))),
            "pnl_pct_of_budget": float(pnl / BUDGET),
            "pnl_pct_of_filled": float(pnl / held_notional),
            "held_notional": str(held_notional),
            "pending_after_exit_notional": str(pending),
            "exit_px": str(exit_px.quantize(Decimal("1"))),
            "worst_drop_after_first_fill": float(low / first_px - 1),
            "worst_low_px": str(low),
        }
    return out


def cost_of_unfilled(
    option_eval: dict, immediate_eval: dict, horizons_h=(1, 24)
) -> dict:
    """Unfilled budget priced at the immediate option's return (its per-won result).

    Positive number = money the unfilled part would have earned (a cost of not being
    filled); negative = money the unfilled part avoided losing.
    """
    unfilled = Decimal(option_eval["unfilled_budget"])
    out = {}
    for h in horizons_h:
        imm = immediate_eval.get(f"h{h}")
        if not imm or imm.get("pnl_pct_of_filled") is None:
            out[f"h{h}"] = None
            continue
        cost = (unfilled * Decimal(str(imm["pnl_pct_of_filled"]))).quantize(
            Decimal("1")
        )
        out[f"h{h}"] = str(cost + 0)  # "+ 0" turns Decimal('-0') into 0
    return out


@dataclass
class Report:
    setup: dict = field(default_factory=lambda: dict(SETUP))
    rows: list[dict] = field(default_factory=list)

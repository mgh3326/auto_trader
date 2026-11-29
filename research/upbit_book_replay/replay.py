"""Order-placement replay over recorded Upbit books and trades (hk 6024).

FROZEN: the manifest pins this file's sha256. Rules are stated in PREREG.md §3.

One ``MarketReplay`` reads one market's records in receive order. At every
decision time τ on the pre-registered grid it opens, for each side and size,
one episode per strategy, and replays the orders those strategies would send.
Every episode is an independent counterfactual: it consumes book depth and
trade volume only for itself, never what another episode consumed, and the
orders never affect the recorded market (our size is assumed too small to).

Fill rules (the only ways a quantity is filled):

``taker``   rule 2 of design 5852 §7.2 / fillwire execsim: an order arrives at
            the first orderbook frame received at or after decision + 1 s and
            takes each displayed opposite level within its limit, best first,
            at the level's price, up to the level's displayed size.
``through`` a resting order fills at its own limit from a recorded trade
            strictly through the limit (buy: trade price < limit) that the
            opposite side initiated (a resting buy needs a seller-initiated
            ``ASK`` trade), by that trade's size. A same-side-initiated print
            through the limit may be the very depth the order already took on
            arrival, so it is not evidence.
``queue``   price-time priority evidence: at arrival the order records the
            displayed size already resting at its own price on its own side
            (zero for a price level that was empty). Trades exactly at the
            limit initiated by the opposite side (a resting buy needs a
            seller-initiated ``ASK`` trade) first drain that queue ahead, and
            only the excess fills the order. Cancellations ahead are ignored,
            which can only delay a fill. A limit below the displayed depth has
            an unknown queue and gets no queue fill.

Never a fill: a touch (the opposite best price reaching or crossing the
limit), a trade at the limit initiated by our own side, a trade at the limit
while the queue ahead is not yet drained, any record inside a gap, anything
at or after the order's expiry.

``execsim_parity=True`` turns the ``queue`` rule off and counts a through
trade whichever side initiated it; that mode reproduces fillwire execsim
``-venue upbit`` ``through`` for a taker intent with no re-quote (parity test
only, never the experiment).

A ``connected`` record that does not close a recorded gap is a restart the
recorder could not mark (kill, power loss): it is treated as a gap that
opened at the previous record.
"""

from __future__ import annotations

import heapq
import itertools
from collections import deque
from dataclasses import dataclass, field, replace
from decimal import ROUND_FLOOR, Decimal

from research.upbit_book_replay.records import NS, Book, Event, Trade
from research.upbit_book_replay.ticks import next_down, next_up

# Pre-registered constants (PREREG.md §3). Changing one is a new manifest version.
DECISION_STEP_S = 300
DECIDE_STALE_S = 2
ARRIVAL_S = 1
ORDER_LIFE_S = 900
WAIT_S = 60
MARK_STALE_S = 60
HORIZONS_S = (60, 300, 900)
MARKOUT_S = (60, 300, 900)
SIZES_KRW = (100_000, 1_000_000, 5_000_000)
SIDES = ("buy", "sell")
STRATEGIES = ("taker_now", "join_touch", "inside_tick", "wait_then_cross")
MIN_ORDER_KRW = Decimal(5000)
QTY_QUANT = Decimal("0.00000001")

_SEEN_TRADES = 200_000


@dataclass
class Fill:
    at: int
    qty: Decimal
    price: Decimal
    source: str  # taker, through, queue


@dataclass
class Order:
    side: str
    limit: Decimal
    qty: Decimal
    due: int
    expiry: int
    role: str  # taker, passive, cross
    open: Decimal = Decimal(0)
    state: str = "pending"  # pending, resting, done, void_gap, unsent
    arrived: int | None = None
    queue_ahead: Decimal | None = None
    touched: bool = False
    fills: list[Fill] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.open = self.qty


@dataclass
class Decision:
    tau: int
    valid: bool
    reason: str = ""
    bid: Decimal | None = None
    ask: Decimal | None = None
    book_age_ns: int | None = None
    #: horizon seconds -> (mid, bid, ask) of the book at τ+h, or None if unknown
    marks: dict[int, tuple[Decimal, Decimal, Decimal] | None] = field(
        default_factory=dict
    )

    @property
    def mid(self) -> Decimal:
        assert self.bid is not None and self.ask is not None
        return (self.bid + self.ask) / 2


@dataclass
class Episode:
    market: str
    decision: Decision
    side: str
    size_krw: int
    strategy: str
    qty: Decimal
    orders: list[Order] = field(default_factory=list)
    flags: set[str] = field(default_factory=set)
    inside_fallback: bool = False
    cross_waiting: bool = False
    #: (fill at, horizon s) -> mid, or None if unknown
    fill_marks: dict[tuple[int, int], Decimal | None] = field(default_factory=dict)

    @property
    def tau(self) -> int:
        return self.decision.tau

    def fills(self) -> list[Fill]:
        return [f for o in self.orders for f in o.fills]

    def filled(self) -> Decimal:
        return sum((f.qty for f in self.fills()), Decimal(0))


def _floor_qty(q: Decimal) -> Decimal:
    return q.quantize(QTY_QUANT, rounding=ROUND_FLOOR)


def _far(side: str, bid: Decimal, ask: Decimal) -> Decimal:
    return ask if side == "buy" else bid


def _near(side: str, bid: Decimal, ask: Decimal) -> Decimal:
    return bid if side == "buy" else ask


class MarketReplay:
    """Single-pass replay of one market. Feed events in file order, then
    ``finish``."""

    def __init__(
        self,
        market: str,
        decision_times: list[int],
        *,
        strategies: tuple[str, ...] = STRATEGIES,
        sizes_krw: tuple[int, ...] = SIZES_KRW,
        sides: tuple[str, ...] = SIDES,
        execsim_parity: bool = False,
    ) -> None:
        self.market = market
        self.strategies = strategies
        self.sizes = sizes_krw
        self.sides = sides
        self.execsim_parity = execsim_parity
        self.decisions: list[Decision] = []
        self.episodes: list[Episode] = []
        self.counts = {
            "records": 0,
            "books": 0,
            "trades": 0,
            "refused": 0,
            "gaps": 0,
            "clock_rewind": 0,
            "snapshot_trades": 0,
            "duplicate_trades": 0,
            "depth_refused": 0,
            "unmarked_restarts": 0,
        }
        self._timers: list[tuple[int, int, int, object]] = []
        self._seq = itertools.count()
        for tau in decision_times:
            self._push(tau, 0, ("decide", tau))
        self._book: Book | None = None
        self._last_at: int | None = None
        self._prev_at: int | None = None
        self._in_gap = False
        self._live: list[Episode] = []  # episodes whose order life is open
        self._pending: list[tuple[Episode, Order]] = []
        self._resting: list[tuple[Episode, Order]] = []
        self._cross_waiting: list[Episode] = []
        self._seen: set[int] = set()
        self._seen_order: deque[int] = deque()
        self._mark_cache: dict[int, tuple[Decimal, Decimal, Decimal] | None] = {}

    # ---------------------------------------------------------------- timers
    def _push(self, t: int, prio: int, payload: object) -> None:
        heapq.heappush(self._timers, (t, prio, next(self._seq), payload))

    def _fire_before(self, at: int) -> None:
        while self._timers and self._timers[0][0] < at:
            t, _, _, payload = heapq.heappop(self._timers)
            self._fire(t, payload)

    def _fire(self, t: int, payload: object) -> None:
        kind = payload[0]  # type: ignore[index]
        if kind == "decide":
            self._decide(t)
        elif kind == "mark":
            _, decision, h = payload  # type: ignore[misc]
            decision.marks[h] = self._mark(t)
        elif kind == "fill_mark":
            _, ep, key = payload  # type: ignore[misc]
            mk = self._mark(t)
            ep.fill_marks[key] = mk[0] if mk else None
        elif kind == "cross":
            _, ep = payload  # type: ignore[misc]
            self._start_cross(ep, t)
        elif kind == "close":
            _, ep = payload  # type: ignore[misc]
            if ep in self._live:
                self._live.remove(ep)

    def _mark(self, t: int) -> tuple[Decimal, Decimal, Decimal] | None:
        if t in self._mark_cache:
            return self._mark_cache[t]
        b = self._book
        val = None
        if b is not None and not self._in_gap and t - b.at <= MARK_STALE_S * NS:
            val = (b.mid, b.bid, b.ask)
        self._mark_cache[t] = val
        if len(self._mark_cache) > 50_000:
            self._mark_cache.clear()
        return val

    # ------------------------------------------------------------- decisions
    def _decide(self, tau: int) -> None:
        b = self._book
        if self._in_gap:
            self.decisions.append(Decision(tau, False, "in_gap"))
            return
        if b is None:
            self.decisions.append(Decision(tau, False, "no_book"))
            return
        age = tau - b.at
        if age > DECIDE_STALE_S * NS:
            self.decisions.append(Decision(tau, False, "stale_book", book_age_ns=age))
            return
        d = Decision(tau, True, bid=b.bid, ask=b.ask, book_age_ns=age)
        self.decisions.append(d)
        for h in HORIZONS_S:
            d.marks[h] = None
            self._push(tau + h * NS, 1, ("mark", d, h))
        mid = d.mid
        for side in self.sides:
            for size in self.sizes:
                qty = _floor_qty(Decimal(size) / mid)
                if qty <= 0 or qty * mid < MIN_ORDER_KRW:
                    continue
                for strat in self.strategies:
                    ep = Episode(self.market, d, side, size, strat, qty)
                    self._open(ep, b)
                    self.episodes.append(ep)
                    self._live.append(ep)
                    self._push(tau + ORDER_LIFE_S * NS, 2, ("close", ep))

    def _open(self, ep: Episode, b: Book) -> None:
        tau, side = ep.tau, ep.side
        due = tau + ARRIVAL_S * NS
        end = tau + ORDER_LIFE_S * NS
        near, far = _near(side, b.bid, b.ask), _far(side, b.bid, b.ask)
        if ep.strategy == "taker_now":
            o = Order(side, far, ep.qty, due, end, "taker")
        elif ep.strategy == "join_touch":
            o = Order(side, near, ep.qty, due, end, "passive")
        elif ep.strategy == "inside_tick":
            price = next_up(near) if side == "buy" else next_down(near)
            inside = price < far if side == "buy" else price > far
            if not inside:
                price, ep.inside_fallback = near, True
            o = Order(side, price, ep.qty, due, end, "passive")
        elif ep.strategy == "wait_then_cross":
            o = Order(side, near, ep.qty, due, tau + WAIT_S * NS, "passive")
            self._push(tau + WAIT_S * NS, 3, ("cross", ep))
        else:
            raise ValueError(f"unknown strategy {ep.strategy}")
        ep.orders.append(o)
        self._pending.append((ep, o))

    def _start_cross(self, ep: Episode, t: int) -> None:
        remaining = ep.qty - ep.filled()
        if remaining <= 0 or t >= ep.tau + ORDER_LIFE_S * NS:
            return
        b = self._book
        if b is not None and not self._in_gap and t - b.at <= DECIDE_STALE_S * NS:
            self._send_cross(ep, b, t, remaining)
        else:
            ep.cross_waiting = True
            self._cross_waiting.append(ep)

    def _send_cross(self, ep: Episode, b: Book, t: int, remaining: Decimal) -> None:
        limit = _far(ep.side, b.bid, b.ask)
        if remaining * limit < MIN_ORDER_KRW:
            ep.flags.add("cross_below_min_order")
            return
        o = Order(
            ep.side,
            limit,
            remaining,
            t + ARRIVAL_S * NS,
            ep.tau + ORDER_LIFE_S * NS,
            "cross",
        )
        ep.orders.append(o)
        self._pending.append((ep, o))

    # ------------------------------------------------------------------ feed
    def feed(self, ev: Event) -> None:
        if ev.kind == "other":
            return
        if self._last_at is not None and ev.at < self._last_at:
            if ev.kind == "gap":
                # A gap marker is never dropped: one stamped before the last
                # record (the synthetic gap of a missing day file, behind a
                # record received just after midnight) opens the gap now.
                ev = replace(ev, at=self._last_at)
            else:
                self.counts["clock_rewind"] += 1
                for ep in self._live:
                    if ev.at < ep.tau + ORDER_LIFE_S * NS:
                        ep.flags.add("clock_rewind")
                return
        self._fire_before(ev.at)
        self._prev_at, self._last_at = self._last_at, ev.at
        self.counts["records"] += 1
        if ev.kind == "book":
            assert ev.book is not None
            self._in_gap = False
            self.counts["books"] += 1
            self._on_book(ev.book)
        elif ev.kind == "trade":
            assert ev.trade is not None
            self._in_gap = False
            self._on_trade(ev.trade)
        elif ev.kind == "gap":
            if not self._in_gap:
                self._open_gap(ev.at)
        elif ev.kind == "connected":
            if not self._in_gap and self._prev_at is not None:
                # A restart without a gap record: unobserved since the
                # previous record.
                self.counts["unmarked_restarts"] += 1
                self._open_gap(self._prev_at)
            self._in_gap = False
        elif ev.kind == "refused":
            self.counts["refused"] += 1

    def _open_gap(self, since: int) -> None:
        """Open a gap observed from ``since``: live episodes whose order
        life (τ, τ + 15 min) contains it are excluded, a child in flight is
        lost, and the pre-gap book is no longer a price."""
        self._in_gap = True
        self.counts["gaps"] += 1
        self._book = None
        for ep in self._live:
            if since < ep.tau + ORDER_LIFE_S * NS:
                ep.flags.add("gap")
        for _, o in self._pending:
            o.state = "void_gap"
        self._pending = []

    def _on_book(self, b: Book) -> None:
        self._book = b
        at = b.at
        if self._cross_waiting:
            waiting, self._cross_waiting = self._cross_waiting, []
            for ep in waiting:
                ep.cross_waiting = False
                remaining = ep.qty - ep.filled()
                if remaining > 0 and at < ep.tau + ORDER_LIFE_S * NS:
                    self._send_cross(ep, b, at, remaining)
        if self._pending:
            still: list[tuple[Episode, Order]] = []
            for ep, o in self._pending:
                if at >= o.expiry:
                    o.state = "unsent"
                    continue
                if at < o.due:
                    still.append((ep, o))
                    continue
                depth = b.depth()
                if depth is None:
                    self.counts["depth_refused"] += 1
                    still.append((ep, o))
                    continue
                self._arrive(ep, o, depth, at)
            self._pending = still
        for _ep, o in self._resting:
            if o.state == "resting" and at < o.expiry and o.arrived != at:
                opp = b.ask if o.side == "buy" else b.bid
                if (opp <= o.limit) if o.side == "buy" else (opp >= o.limit):
                    o.touched = True

    def _arrive(self, ep: Episode, o: Order, depth: tuple, at: int) -> None:
        asks, bids = depth
        o.arrived = at
        o.state = "resting"
        opposite = asks if o.side == "buy" else bids
        for lvl in opposite:
            if o.open <= 0:
                break
            ok = lvl.price <= o.limit if o.side == "buy" else lvl.price >= o.limit
            if not ok:
                break
            self._fill(ep, o, at, min(lvl.qty, o.open), lvl.price, "taker")
        if o.open <= 0:
            return
        own = bids if o.side == "buy" else asks
        best, worst = own[0].price, own[-1].price
        if (o.limit > best) if o.side == "buy" else (o.limit < best):
            o.queue_ahead = Decimal(0)
        else:
            at_price = [lvl.qty for lvl in own if lvl.price == o.limit]
            if at_price:
                o.queue_ahead = at_price[0]
            elif (o.limit >= worst) if o.side == "buy" else (o.limit <= worst):
                o.queue_ahead = Decimal(0)
            else:
                o.queue_ahead = None
        self._resting.append((ep, o))

    def _on_trade(self, t: Trade) -> None:
        if t.snapshot:
            self.counts["snapshot_trades"] += 1
            return
        if t.seq:
            if t.seq in self._seen:
                self.counts["duplicate_trades"] += 1
                return
            self._seen.add(t.seq)
            self._seen_order.append(t.seq)
            if len(self._seen_order) > _SEEN_TRADES:
                self._seen.discard(self._seen_order.popleft())
        self.counts["trades"] += 1
        if not self._resting:
            return
        keep: list[tuple[Episode, Order]] = []
        for ep, o in self._resting:
            if o.state != "resting" or o.open <= 0:
                continue
            if t.at >= o.expiry:
                o.state = "done"
                continue
            keep.append((ep, o))
            if o.side == "buy":
                through, at_limit, opposite = (
                    t.price < o.limit,
                    t.price == o.limit,
                    t.aggressor == "ASK",
                )
            else:
                through, at_limit, opposite = (
                    t.price > o.limit,
                    t.price == o.limit,
                    t.aggressor == "BID",
                )
            if through and (opposite or self.execsim_parity):
                if o.queue_ahead is not None:
                    o.queue_ahead = Decimal(0)
                self._fill(ep, o, t.at, min(t.qty, o.open), o.limit, "through")
            elif at_limit:
                o.touched = True
                if not self.execsim_parity and opposite and o.queue_ahead is not None:
                    take = t.qty
                    if o.queue_ahead >= take:
                        o.queue_ahead -= take
                    else:
                        excess = take - o.queue_ahead
                        o.queue_ahead = Decimal(0)
                        self._fill(ep, o, t.at, min(excess, o.open), o.limit, "queue")
        self._resting = [
            (ep, o) for ep, o in keep if o.state == "resting" and o.open > 0
        ]

    def _fill(
        self, ep: Episode, o: Order, at: int, qty: Decimal, price: Decimal, source: str
    ) -> None:
        if qty <= 0 or self._in_gap or at >= o.expiry:
            return
        o.fills.append(Fill(at, qty, price, source))
        o.open -= qty
        if o.open <= 0:
            o.state = "done"
        for h in MARKOUT_S:
            key = (at, h)
            if key not in ep.fill_marks:
                ep.fill_marks[key] = None
                self._push(at + h * NS, 1, ("fill_mark", ep, key))

    # ---------------------------------------------------------------- finish
    def finish(self) -> None:
        """End of the recording: timers past the last record stay unresolved
        (their marks are unknown), and an episode whose order life the
        recording did not cover is flagged ``unfinished``."""
        last = self._last_at
        if last is not None:
            self._fire_before(last + 1)
        for t, _, _, payload in self._timers:
            if payload[0] == "decide":  # type: ignore[index]
                self.decisions.append(Decision(t, False, "no_data"))
        self._timers = []
        for ep in self.episodes:
            if last is None or last < ep.tau + ORDER_LIFE_S * NS:
                ep.flags.add("unfinished")
        self.decisions.sort(key=lambda d: d.tau)

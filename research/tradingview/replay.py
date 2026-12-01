"""AT replays of the mirrored rules on caller-supplied bars.

Each replay calls the same pure rule modules the runtime uses — ``level_plans``
``build_plan``, the TREND strategy's ``momentum_sign``/``realized_vol_annual``
and the Upbit pullback family's ``evaluate_pullback``/``evaluate_exit`` — and
only supplies the execution model (fill and exit ordering) that the Pine mirror
implements. No database, broker, clock or order path is touched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from app.services.brokers.binance.trend import constants as trend_constants
from app.services.brokers.binance.trend import sizing as trend_sizing
from app.services.brokers.binance.trend import strategy as trend_strategy
from app.services.level_plans import rules as level_rules
from app.services.level_plans import vocabulary as level_vocabulary
from app.services.upbit_krw_strategy import constants as upbit_constants
from app.services.upbit_krw_strategy import exits as upbit_exits
from app.services.upbit_krw_strategy import signals as upbit_signals
from app.services.upbit_krw_strategy import sizing as upbit_sizing
from research.nautilus_scalping.rob974_features import FOUR_HOUR_MS

from .bars import BarRow

RULES: tuple[str, ...] = ("level_plan", "trend_tsmom", "rsi_band")
_DAY = timedelta(days=1)
_QTY_STEP = Decimal("1e-8")


@dataclass(frozen=True, slots=True)
class ReplayTrade:
    side: str  # "long" | "short"
    entry_time: datetime
    entry_price: Decimal
    exit_time: datetime
    exit_price: Decimal
    quantity: Decimal | None
    pnl: Decimal | None
    exit_reason: str
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenPosition:
    side: str
    entry_time: datetime
    entry_price: Decimal
    quantity: Decimal | None
    note: str


@dataclass(frozen=True, slots=True)
class ReplayResult:
    rule: str
    symbol: str
    trades: tuple[ReplayTrade, ...]
    open_positions: tuple[OpenPosition, ...]


def _pnl(
    side: str, entry: Decimal, exit_price: Decimal, qty: Decimal | None
) -> Decimal | None:
    if qty is None:
        return None
    if side == "long":
        return (exit_price - entry) * qty
    return (entry - exit_price) * qty


def _floor8(value: Decimal) -> Decimal:
    return value.quantize(_QTY_STEP, rounding=ROUND_DOWN)


# --------------------------------------------------------------------------
# level-plan-v1
# --------------------------------------------------------------------------


def _level_bar(row: BarRow) -> level_rules.Bar:
    return level_rules.Bar(
        time=row.time,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        volume=row.volume,
    )


def _level_expiry(bars: list[BarRow], index: int, market: str) -> datetime:
    if market in level_vocabulary.CRYPTO_MARKETS:
        return bars[index].time + timedelta(days=level_vocabulary.CRYPTO_EXPIRY_DAYS)
    step = level_vocabulary.EQUITY_EXPIRY_SESSIONS
    if index + step < len(bars):
        return bars[index + step].time
    return bars[index].time + timedelta(days=step)


def _level_validity(market: str) -> int:
    if market in level_vocabulary.CRYPTO_MARKETS:
        return level_vocabulary.CRYPTO_EXPIRY_DAYS
    return level_vocabulary.EQUITY_EXPIRY_SESSIONS


def replay_level_plan(
    bars: list[BarRow],
    *,
    symbol: str,
    market: str,
    budget: Decimal | None = None,
) -> ReplayResult:
    """Replay ``level-plan-v1`` with resting limit entry and stop/target exits.

    Execution model (mirrored by ``pine/level_plan_v1.pine``): one plan is
    placed at a bar close, its limit buy stays live until the plan's
    ``valid_until`` (never re-priced by an intervening bar) and a later bar
    fills it at the limit, or at its open when the open is better. An unfilled
    plan expires and the next plan is built at the first bar after the window.
    The stop and target become active on the bar after the fill; when both are
    touched in one bar the stop is taken (conservative) and the trade is noted.
    """
    trades: list[ReplayTrade] = []
    open_positions: list[OpenPosition] = []
    level_bars = [_level_bar(row) for row in bars]
    validity = _level_validity(market)
    index = 0
    while index < len(bars):
        request = level_rules.PlanRequest(
            market=market,
            symbol=symbol,
            bars=tuple(level_bars[: index + 1]),
            cutoff=bars[index].time,
            observed_at=bars[index].time,
            expires_at=_level_expiry(bars, index, market),
            budget=budget,
        )
        plan = level_rules.build_plan(request)
        limit_price = plan.buy_limit_price
        if plan.state != "active" or limit_price is None:
            index += 1
            continue
        stop_price = plan.stop_price
        target_price = plan.sell_target_price
        valid_until = plan.valid_until
        fill_index: int | None = None
        fill_price: Decimal | None = None
        #: The order is live only inside the plan's validity: bounded by the
        #: plan's time and by at most ``validity`` rows.
        resume_index: int | None = None
        last_bar = index
        while last_bar + 1 < len(bars) and last_bar + 1 - index <= validity:
            position = last_bar + 1
            bar = bars[position]
            if valid_until is not None and bar.time > valid_until:
                # The plan expired between closes; the next plan starts at the
                # first observed close at or after the expiry.
                resume_index = position
                break
            last_bar = position
            if bar.low <= limit_price:
                fill_index = position
                fill_price = min(bar.open, limit_price)
                break
        if fill_index is None or fill_price is None:
            # Planning resumes where the Pine can cancel and re-plan: at the
            # expiry bar when it was observed, otherwise at the last in-window
            # bar (row-capped window) or at the first observed close after
            # expiry (time-capped window).
            resume = resume_index if resume_index is not None else last_bar
            if (
                valid_until is not None
                and last_bar > index
                and bars[last_bar].time >= valid_until
            ):
                resume = last_bar
            if resume >= len(bars):
                break
            index = max(resume, index + 1)
            continue
        quantity = plan.quantity
        notes: list[str] = []
        exit_index: int | None = None
        exit_price: Decimal | None = None
        exit_reason = ""
        for position in range(fill_index + 1, len(bars)):
            bar = bars[position]
            stop_hit = stop_price is not None and bar.low <= stop_price
            target_hit = target_price is not None and bar.high >= target_price
            if stop_hit and stop_price is not None:
                exit_price = min(bar.open, stop_price)
                exit_index, exit_reason = position, "stop"
                if target_hit:
                    notes.append("same_bar_stop_and_target")
                break
            if target_hit and target_price is not None:
                exit_price = max(bar.open, target_price)
                exit_index, exit_reason = position, "target"
                break
        if exit_index is None or exit_price is None:
            open_positions.append(
                OpenPosition(
                    side="long",
                    entry_time=bars[fill_index].time,
                    entry_price=fill_price,
                    quantity=quantity,
                    note="no_exit_before_bars_end",
                )
            )
            break
        trades.append(
            ReplayTrade(
                side="long",
                entry_time=bars[fill_index].time,
                entry_price=fill_price,
                exit_time=bars[exit_index].time,
                exit_price=exit_price,
                quantity=quantity,
                pnl=_pnl("long", fill_price, exit_price, quantity),
                exit_reason=exit_reason,
                notes=tuple(notes),
            )
        )
        index = exit_index + 1
    return ReplayResult(
        rule="level_plan",
        symbol=symbol,
        trades=tuple(trades),
        open_positions=tuple(open_positions),
    )


# --------------------------------------------------------------------------
# TREND-TSMOM-v1
# --------------------------------------------------------------------------


def _trend_bar(row: BarRow) -> trend_strategy.TrendBar4h:
    close_ms = int(row.time.timestamp() * 1000)
    start_ms = close_ms - FOUR_HOUR_MS
    return trend_strategy.TrendBar4h(
        ts=start_ms,
        close_ts=close_ms,
        open=float(row.open),
        high=float(row.high),
        low=float(row.low),
        close=float(row.close),
        volume=float(row.volume or 0),
        is_segment_start=True,
        close_text=str(row.close),
    )


def _spacing_ok(bars: list[BarRow], *, hours: int) -> bool:
    step = timedelta(hours=hours)
    return all(bars[i].time - bars[i - 1].time == step for i in range(1, len(bars)))


def replay_trend_tsmom(
    bars: list[BarRow],
    *,
    symbol: str,
    lookback_days: int = trend_constants.SEAL_LOOKBACK_DAYS,
    hard_stop_fraction: Decimal = trend_constants.SEAL_HARD_STOP_FRACTION,
) -> ReplayResult:
    """Replay TREND-TSMOM-v1 on complete UTC 4h bars.

    The signal is the AT function at bar close; entries, flips and time exits
    are taken at that close (the Pine sets ``process_orders_on_close``), and the
    hard stop is a resting stop checked from the bar after entry. A bar that
    stopped or timed out a position does not re-enter on its own close.
    """
    if not _spacing_ok(bars, hours=4):
        raise ValueError("trend replay needs gap-free 4h bars (bar-end stamps)")
    trend_bars = tuple(_trend_bar(row) for row in bars)
    time_exit = timedelta(days=trend_constants.TIME_EXIT_DAYS)
    trades: list[ReplayTrade] = []
    side: str | None = None
    entry_price = Decimal(0)
    entry_time: datetime | None = None
    entry_index = -1
    stop_price: Decimal | None = None
    quantity: Decimal | None = None

    def close_trade(price: Decimal, at: datetime, reason: str) -> None:
        assert side is not None and entry_time is not None
        trades.append(
            ReplayTrade(
                side=side,
                entry_time=entry_time,
                entry_price=entry_price,
                exit_time=at,
                exit_price=price,
                quantity=quantity,
                pnl=_pnl(side, entry_price, price, quantity),
                exit_reason=reason,
            )
        )

    for index, row in enumerate(bars):
        blocked = False
        if side is not None and index > entry_index and stop_price is not None:
            if side == "long" and row.low <= stop_price:
                close_trade(min(row.open, stop_price), row.time, "hard_stop")
                side, blocked = None, True
            elif side == "short" and row.high >= stop_price:
                close_trade(max(row.open, stop_price), row.time, "hard_stop")
                side, blocked = None, True
        if (
            side is not None
            and entry_time is not None
            and row.time - entry_time >= time_exit
        ):
            close_trade(row.close, row.time, "time_exit")
            side, blocked = None, True

        window = trend_bars[: index + 1]
        decision_ts = trend_bars[index].close_ts
        sign = trend_strategy.momentum_sign(
            window, decision_ts=decision_ts, lookback_days=lookback_days
        )
        sigma = trend_strategy.realized_vol_annual(window, decision_ts=decision_ts)
        side_now = "long" if sign == "BUY" else "short" if sign == "SELL" else None
        if side is not None and side_now is not None and side_now != side:
            close_trade(row.close, row.time, "signal_flip")
            side, blocked = None, False
        if side is None and not blocked and side_now is not None and sigma is not None:
            sized = _floor8(trend_sizing.target_notional(sigma) / row.close)
            if sized > 0:
                side = side_now
                entry_price = row.close
                entry_time = row.time
                entry_index = index
                quantity = sized
                factor = (
                    1 - hard_stop_fraction if side == "long" else 1 + hard_stop_fraction
                )
                stop_price = entry_price * factor
    open_positions: tuple[OpenPosition, ...] = ()
    if side is not None and entry_time is not None:
        open_positions = (
            OpenPosition(
                side=side,
                entry_time=entry_time,
                entry_price=entry_price,
                quantity=quantity,
                note="no_exit_before_bars_end",
            ),
        )
    return ReplayResult(
        rule="trend_tsmom",
        symbol=symbol,
        trades=tuple(trades),
        open_positions=open_positions,
    )


# --------------------------------------------------------------------------
# RSI band (Upbit pullback family)
# --------------------------------------------------------------------------


def _daily_consecutive(bars: list[BarRow], index: int, count: int) -> bool:
    if index - count + 1 < 0:
        return False
    return all(
        bars[index - k].time - bars[index - k - 1].time == _DAY
        for k in range(count - 1)
    )


def _window_newest_first(bars: list[BarRow], index: int) -> tuple[Decimal, ...]:
    return tuple(
        bars[index - k].close for k in range(upbit_constants.LOOKBACK_DAYS + 1)
    )


def replay_rsi_band(bars: list[BarRow], *, symbol: str) -> ReplayResult:
    """Replay the Upbit pullback family (RSI band re-entry) on daily bars.

    Entry is ``evaluate_pullback`` (R60 > 0, RSI14 <= 40, close > previous
    close) plus the AT re-entry ban; exits are the AT intrabar hard stop and
    ``evaluate_exit`` (trend exit, time stop) at each bar close.
    """
    needed = upbit_constants.LOOKBACK_DAYS + 1
    trades: list[ReplayTrade] = []
    side: str | None = None
    entry_price = Decimal(0)
    entry_time: datetime | None = None
    entry_index = -1
    stop_price: Decimal | None = None
    quantity: Decimal | None = None
    banned_until: datetime | None = None
    open_positions: tuple[OpenPosition, ...] = ()

    def exit_trade(price: Decimal, at: datetime, reason: str) -> None:
        assert entry_time is not None
        trades.append(
            ReplayTrade(
                side="long",
                entry_time=entry_time,
                entry_price=entry_price,
                exit_time=at,
                exit_price=price,
                quantity=quantity,
                pnl=_pnl("long", entry_price, price, quantity),
                exit_reason=reason,
            )
        )

    for index, row in enumerate(bars):
        # The 61-close window only gates a new entry. An open position must be
        # managed on every bar, including a bar after a missing calendar day.
        window: tuple[Decimal, ...] | None = None
        if index >= needed - 1 and _daily_consecutive(bars, index, needed):
            window = _window_newest_first(bars, index)
        if side is not None and index > entry_index and stop_price is not None:
            if row.low <= stop_price:
                exit_price = min(row.open, stop_price)
                reason = upbit_exits.EXIT_HARD_STOP
                exit_trade(exit_price, row.time, reason)
                if upbit_exits.triggers_reentry_ban(
                    reason=reason,
                    avg_entry_price=entry_price,
                    exit_avg_price=exit_price,
                ):
                    banned_until = upbit_exits.reentry_banned_until(row.time)
                side = None
        if side is not None:
            # ``None`` (an unprovable 61-close window) is the AT "unverified"
            # trend input; the time stop is still judged.
            decision = upbit_exits.evaluate_exit(
                avg_entry_price=entry_price,
                best_bid_price=row.close,
                is_decision_slot=True,
                r60=upbit_signals.r60(window) if window is not None else None,
                decision_slots_since_fill=index - entry_index,
            )
            if decision.exit and decision.reason is not None:
                reason = decision.reason
                exit_trade(row.close, row.time, reason)
                if upbit_exits.triggers_reentry_ban(
                    reason=reason,
                    avg_entry_price=entry_price,
                    exit_avg_price=row.close,
                ):
                    banned_until = upbit_exits.reentry_banned_until(row.time)
                side = None
        if side is not None:
            continue
        if window is None:
            continue
        if banned_until is not None and row.time < banned_until:
            continue
        if not upbit_signals.evaluate_pullback(window).enter:
            continue
        sigma = upbit_sizing.realized_vol_annual(window)
        if sigma is None:
            continue
        target = upbit_sizing.target_notional_krw(sigma)
        if target < upbit_constants.MIN_ENTRY_NOTIONAL_KRW:
            continue
        sized = upbit_sizing.floor_quantity(target / row.close)
        if sized <= 0 or sized * row.close < upbit_constants.MIN_ORDER_KRW:
            continue
        side = "long"
        entry_price = row.close
        entry_time = row.time
        entry_index = index
        quantity = sized
        stop_price = upbit_exits.hard_stop_price(entry_price)
    if side is not None and entry_time is not None:
        open_positions = (
            OpenPosition(
                side=side,
                entry_time=entry_time,
                entry_price=entry_price,
                quantity=quantity,
                note="no_exit_before_bars_end",
            ),
        )
    return ReplayResult(
        rule="rsi_band",
        symbol=symbol,
        trades=tuple(trades),
        open_positions=open_positions,
    )


def replay(
    rule: str,
    bars: list[BarRow],
    *,
    symbol: str,
    market: str | None = None,
    budget: Decimal | None = None,
) -> ReplayResult:
    if rule == "level_plan":
        if market is None:
            raise ValueError("level_plan replay needs --market")
        return replay_level_plan(bars, symbol=symbol, market=market, budget=budget)
    if rule == "trend_tsmom":
        return replay_trend_tsmom(bars, symbol=symbol)
    if rule == "rsi_band":
        return replay_rsi_band(bars, symbol=symbol)
    raise ValueError(f"unknown rule {rule!r}")


__all__ = [
    "OpenPosition",
    "RULES",
    "ReplayResult",
    "ReplayTrade",
    "replay",
    "replay_level_plan",
    "replay_rsi_band",
    "replay_trend_tsmom",
]

"""Hour-by-hour USD-M portfolio simulation for the three pre-registered variants.

Accounting (all in units of starting capital, float64):

* Trade P&L is marked to the trade-price path. Between marks the quantity is
  constant; every trade executes at a trade price and pays the fee and the
  slippage on its notional.
* Funding is paid at each settlement hour on the quantity held before any
  change in that hour, valued at the mark-price open of that hour:
  ``payment = -quantity * mark_open * rate`` (longs pay a positive rate).
* Fees and slippage are separate running totals. Equity is
  ``1 + trade P&L + funding - fees - slippage``.

Decisions:

* v1 / v2 (Carver EWMAC): rebalance to target exposure at the 00:00 UTC open,
  using the forecast from closes of the previous UTC day. v2 scales exposure by
  ``SIGMA_STAR / sigma_ann``. There are no stops.
* v3 (TREND-TSMOM re-expressed): evaluate at every 4th hour (the TREND tick
  cadence). Exits are checked in order hard stop, signal flip, 30-day time
  exit. A hard stop fills at the 10% stop price on the 1h trade low or high, or
  at the bar open when the bar gaps through it. Entries are sized
  ``W * min(1, SIGMA_STAR / sigma_hat)`` of equity. Two consecutive exits that
  are both hard stops, within one UTC day, block entries until the day changes.

Signals read closes at index ``d - 1`` only, so no decision sees its own day.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .constants import (
    EXPOSURE_CAP_MULTIPLE,
    FORECAST_TARGET_ABS,
    HARD_STOP_FRACTION,
    KILL_SWITCH_CONSECUTIVE_STOPS,
    MAX_CONCURRENT_POSITIONS,
    SIGMA_STAR,
    SLIPPAGE_BPS,
    TAKER_FEE,
    TIME_EXIT_DAYS,
    TREND_TICK_HOURS,
    VARIANTS,
    VOL_SPAN_EWMAC,
    WARMUP_DAYS,
    W,
)
from .data import Panel
from .signals import (
    annualise,
    ewm_daily_sigma,
    ewmac_forecast,
    trend_sigma_annual,
    trend_signal,
)


class KillSwitch:
    """Two consecutive hard stops within one UTC day block entries until it ends.

    "Consecutive" is over the portfolio's exits in time order, so any non-stop
    exit between two stops resets the count. Only the locked value 2 is
    implemented; another value fails closed.
    """

    def __init__(self, consecutive: int = KILL_SWITCH_CONSECUTIVE_STOPS) -> None:
        if consecutive != 2:
            raise ValueError(
                "only the locked value of 2 consecutive stops is implemented"
            )
        self.latched_day = -1
        self._previous_reason: str | None = None
        self._previous_day = -1

    def record_exit(self, reason: str, day: int) -> None:
        if (
            reason == "hard_stop"
            and self._previous_reason == "hard_stop"
            and self._previous_day == day
        ):
            self.latched_day = day
        self._previous_reason = reason
        self._previous_day = day

    def blocks_entries(self, day: int) -> bool:
        return self.latched_day == day


@dataclass(frozen=True)
class CostModel:
    taker_fee: float = TAKER_FEE
    slippage_bps: float = SLIPPAGE_BPS


@dataclass(frozen=True)
class Event:
    day: int
    hour_index: int
    symbol: str
    action: str
    reason: str
    quantity_before: float
    quantity_after: float
    price: float


@dataclass
class VariantResult:
    variant: str
    #: Cumulative totals at the end of each UTC day (length = days).
    trade_pnl: np.ndarray
    funding: np.ndarray
    fee: np.ndarray
    slippage: np.ndarray
    traded_notional: np.ndarray
    equity: np.ndarray
    #: Per symbol: notional exposure over equity at the end of each day.
    exposure: dict[str, np.ndarray]
    #: Per symbol cumulative trade P&L and funding.
    symbol_trade_pnl: dict[str, np.ndarray]
    symbol_funding: dict[str, np.ndarray]
    events: list[Event] = field(default_factory=list)
    unverified_decisions: int = 0


@dataclass
class _SymbolState:
    quantity: float = 0.0
    side: int = 0
    entry_hour: int = -1
    stop: float = math.nan
    last_mark: float = math.nan


def _forecasts_and_sizing(
    panel: Panel, variant: str
) -> dict[str, dict[str, np.ndarray]]:
    """Precompute daily inputs from daily closes (index t uses closes <= t)."""
    out: dict[str, dict[str, np.ndarray]] = {}
    for symbol, series in panel.series.items():
        closes = series.trade_close[23::24]
        if variant in ("v1-ewmac-fixed", "v2-ewmac-voltarget"):
            sigma_daily = ewm_daily_sigma(closes, VOL_SPAN_EWMAC)
            out[symbol] = {
                "forecast": ewmac_forecast(closes, sigma_daily),
                "sigma_ann": annualise(sigma_daily),
            }
        else:
            out[symbol] = {
                "signal": trend_signal(closes).astype(np.float64),
                "sigma_hat": trend_sigma_annual(closes),
            }
    return out


def simulate(
    panel: Panel,
    variant: str,
    *,
    costs: CostModel = CostModel(),
) -> VariantResult:
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}")
    symbols = tuple(panel.series)
    days = panel.days
    hours = len(panel.hours_ms)
    inputs = _forecasts_and_sizing(panel, variant)
    is_trend = variant == "v3-trend-l60"
    slip_rate = costs.slippage_bps / 10_000.0

    state = {s: _SymbolState() for s in symbols}
    trade_pnl = 0.0
    funding_total = 0.0
    fee_total = 0.0
    slip_total = 0.0
    traded_total = 0.0
    symbol_pnl = dict.fromkeys(symbols, 0.0)
    symbol_funding = dict.fromkeys(symbols, 0.0)
    kill = KillSwitch()
    unverified = 0
    events: list[Event] = []

    out_equity = np.zeros(days)
    out_trade = np.zeros(days)
    out_funding = np.zeros(days)
    out_fee = np.zeros(days)
    out_slip = np.zeros(days)
    out_traded = np.zeros(days)
    out_exposure = {s: np.zeros(days) for s in symbols}
    out_symbol_pnl = {s: np.zeros(days) for s in symbols}
    out_symbol_funding = {s: np.zeros(days) for s in symbols}

    def equity_now() -> float:
        return 1.0 + trade_pnl + funding_total - fee_total - slip_total

    def trade(
        symbol: str,
        new_quantity: float,
        price: float,
        reason: str,
        hour: int,
        action: str,
    ) -> None:
        nonlocal fee_total, slip_total, traded_total
        st = state[symbol]
        delta = new_quantity - st.quantity
        if delta == 0.0:
            return
        notional = abs(delta) * price
        fee_total += costs.taker_fee * notional
        slip_total += slip_rate * notional
        traded_total += notional
        events.append(
            Event(
                day=hour // 24,
                hour_index=hour,
                symbol=symbol,
                action=action,
                reason=reason,
                quantity_before=st.quantity,
                quantity_after=new_quantity,
                price=price,
            )
        )
        st.quantity = new_quantity

    def exit_position(symbol: str, price: float, reason: str, hour: int) -> None:
        st = state[symbol]
        trade(symbol, 0.0, price, reason, hour, "close")
        st.side = 0
        st.entry_hour = -1
        st.stop = math.nan
        kill.record_exit(reason, hour // 24)

    def decide_ewmac(day: int, hour: int) -> None:
        nonlocal unverified
        equity = equity_now()
        for symbol in symbols:
            series = panel.series[symbol]
            op = float(series.trade_open[hour])
            data = inputs[symbol]
            forecast = data["forecast"][day - 1]
            if not math.isfinite(forecast):
                unverified += 1
                target_exposure = 0.0
            elif variant == "v1-ewmac-fixed":
                target_exposure = W * forecast / FORECAST_TARGET_ABS
            else:
                sigma = data["sigma_ann"][day - 1]
                if not math.isfinite(sigma) or sigma <= 0:
                    unverified += 1
                    target_exposure = 0.0
                else:
                    target_exposure = (
                        W * forecast / FORECAST_TARGET_ABS * SIGMA_STAR / sigma
                    )
            cap = EXPOSURE_CAP_MULTIPLE * W
            target_exposure = min(cap, max(-cap, target_exposure))
            trade(
                symbol,
                target_exposure * equity / op,
                op,
                "rebalance",
                hour,
                "resize",
            )

    def decide_trend(day: int, hour: int) -> None:
        equity = equity_now()
        for symbol in symbols:
            series = panel.series[symbol]
            op = float(series.trade_open[hour])
            st = state[symbol]
            data = inputs[symbol]
            signal = int(data["signal"][day - 1])
            if st.quantity != 0.0:
                if signal != 0 and signal != st.side:
                    exit_position(symbol, op, "signal_flip", hour)
                elif hour - st.entry_hour >= TIME_EXIT_DAYS * 24:
                    exit_position(symbol, op, "time_exit", hour)
        open_count = sum(1 for s in symbols if state[s].quantity != 0.0)
        gross = (
            sum(
                abs(state[s].quantity) * float(panel.series[s].trade_open[hour])
                for s in symbols
            )
            / equity
        )
        for symbol in symbols:
            st = state[symbol]
            if st.quantity != 0.0:
                continue
            data = inputs[symbol]
            signal = int(data["signal"][day - 1])
            sigma = data["sigma_hat"][day - 1]
            if signal == 0 or not math.isfinite(sigma):
                continue
            if kill.blocks_entries(day) or open_count >= MAX_CONCURRENT_POSITIONS:
                continue
            op = float(panel.series[symbol].trade_open[hour])
            size = W * min(1.0, SIGMA_STAR / sigma)
            if gross + size > 1.0 + 1e-12:
                continue
            quantity = signal * size * equity / op
            trade(symbol, quantity, op, "entry", hour, "open")
            st.side = signal
            st.entry_hour = hour
            st.stop = (
                op * (1.0 - HARD_STOP_FRACTION)
                if signal > 0
                else op * (1.0 + HARD_STOP_FRACTION)
            )
            open_count += 1
            gross += size

    for hour in range(hours):
        day, hour_of_day = divmod(hour, 24)
        # 1) mark the open gap, then pay funding at this hour's settlement.
        for symbol in symbols:
            series = panel.series[symbol]
            st = state[symbol]
            op = float(series.trade_open[hour])
            if hour == 0 or not math.isfinite(st.last_mark):
                st.last_mark = op
            inc = st.quantity * (op - st.last_mark)
            symbol_pnl[symbol] += inc
            trade_pnl += inc
            st.last_mark = op
            rate = float(series.funding_rate[hour])
            if math.isfinite(rate) and st.quantity != 0.0:
                payment = -st.quantity * float(series.mark_open[hour]) * rate
                symbol_funding[symbol] += payment
                funding_total += payment

        # 2) decisions at the tick.
        if day >= WARMUP_DAYS:
            if not is_trend and hour_of_day == 0:
                decide_ewmac(day, hour)
            elif is_trend and hour_of_day % TREND_TICK_HOURS == 0:
                decide_trend(day, hour)

        # 3) intrabar stops (TREND only) and the mark to the hour close.
        for symbol in symbols:
            series = panel.series[symbol]
            st = state[symbol]
            if is_trend and st.quantity != 0.0 and math.isfinite(st.stop):
                op = float(series.trade_open[hour])
                low = float(series.trade_low[hour])
                high = float(series.trade_high[hour])
                if st.side > 0:
                    triggered = low <= st.stop
                    fill = op if op <= st.stop else st.stop
                else:
                    triggered = high >= st.stop
                    fill = op if op >= st.stop else st.stop
                if triggered:
                    inc = st.quantity * (fill - st.last_mark)
                    symbol_pnl[symbol] += inc
                    trade_pnl += inc
                    st.last_mark = fill
                    exit_position(symbol, fill, "hard_stop", hour)
            close = float(series.trade_close[hour])
            inc = st.quantity * (close - st.last_mark)
            symbol_pnl[symbol] += inc
            trade_pnl += inc
            st.last_mark = close

        # 4) end-of-day snapshot.
        if hour_of_day == 23:
            equity = equity_now()
            out_equity[day] = equity
            out_trade[day] = trade_pnl
            out_funding[day] = funding_total
            out_fee[day] = fee_total
            out_slip[day] = slip_total
            out_traded[day] = traded_total
            for symbol in symbols:
                series = panel.series[symbol]
                st = state[symbol]
                close = float(series.trade_close[hour])
                out_exposure[symbol][day] = st.quantity * close / equity
                out_symbol_pnl[symbol][day] = symbol_pnl[symbol]
                out_symbol_funding[symbol][day] = symbol_funding[symbol]

    return VariantResult(
        variant=variant,
        trade_pnl=out_trade,
        funding=out_funding,
        fee=out_fee,
        slippage=out_slip,
        traded_notional=out_traded,
        equity=out_equity,
        exposure=out_exposure,
        symbol_trade_pnl=out_symbol_pnl,
        symbol_funding=out_symbol_funding,
        events=events,
        unverified_decisions=unverified,
    )

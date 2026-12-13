"""Causal detection and closed-minute decisions for hk 8932."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import numpy as np
from pydantic import BaseModel

from research.fib_reaction.bars import BarSeries
from research.fvg.detect import detect as detect_fvg
from research.order_block import config as research
from research.order_block.detect import Pivots, block_flags

MINUTE = 60
HOUR = 60 * MINUTE
LIFE = HOUR * research.EXPIRY_BARS
SYMBOLS = research.SYMBOLS
BUDGET = Decimal("300")
MAX_OPEN = 6
FEE = Decimal(str(research.FEE_PER_SIDE))
WEIGHTS = tuple(Decimal(str(weight)) for _, weight in research.LADDER)
ZERO = Decimal(0)
Arm = Literal["ob", "fvg"]
Trigger = Literal["t1", "t2", "stop", "expiry"]


@dataclass(frozen=True)
class Bar:
    start: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class Zone(BaseModel, frozen=True):
    symbol: str
    arm: Arm
    formed: int
    sign: int
    top: Decimal
    mid: Decimal
    bottom: Decimal
    stop: Decimal
    t1: Decimal | None
    exclusion: str | None = None

    @property
    def key(self) -> str:
        return f"{self.symbol}:{self.arm}:{self.formed}"

    @property
    def expiry(self) -> int:
        return self.formed + LIFE

    @property
    def levels(self) -> tuple[Decimal, Decimal, Decimal]:
        return self.top, self.mid, self.bottom

    @property
    def risk(self) -> Decimal:
        return sum(
            (w * (p - self.stop) for w, p in zip(WEIGHTS, self.levels, strict=True)),
            ZERO,
        )


def _series(symbol: str, hours: list[Bar]) -> BarSeries:
    o, h, lo, c = [
        np.array([float(getattr(bar, attr)) for bar in hours])
        for attr in ("open", "high", "low", "close")
    ]
    return BarSeries(
        symbol,
        "1h",
        60,
        hours[0].start,
        np.ones(len(hours), dtype=bool),
        o,
        h,
        lo,
        c,
        hours[-1].start + HOUR,
        hours[-1].start + 2 * HOUR,
    )


def detect_latest(symbol: str, hours: list[Bar]) -> list[Zone]:
    """Do not feed future bars to the historical study's end-of-window filter."""
    if symbol not in SYMBOLS or len(hours) < research.ATR_PERIOD + 1:
        return []
    if any(
        b.start - a.start != HOUR for a, b in zip(hours[:-1], hours[1:], strict=True)
    ):
        raise ValueError("gap_hours")
    series = _series(symbol, hours)
    formed = hours[-1].start + HOUR
    zones = []
    sign = int(block_flags(series)[-2])
    if sign:
        seed = hours[-2]
        top, bottom, stop = (
            (seed.open, seed.close, seed.low)
            if sign == 1
            else (-seed.open, -seed.close, -seed.high)
        )
        pivots = Pivots(series)
        swing = pivots.swing(sign, "target", len(hours) - 3, 0)
        target = Decimal(str(swing[1])) if swing else None
        zone = _zone(symbol, "ob", formed, sign, top, bottom, stop, target)
        atr = float(pivots.atr[-1])
        if sign == 1 and (not np.isfinite(atr) or atr <= 0):
            zone = zone.model_copy(update={"exclusion": "no_atr"})
        elif zone.exclusion is None and float(zone.risk) < research.MIN_RISK_ATR * atr:
            zone = zone.model_copy(update={"exclusion": "risk_too_small"})
        zones.append(zone)
    for box, _, _ in detect_fvg(series):
        if box.confirmed_at == formed:
            # FVG target starts at the confirming bar high and can rise through
            # the closed hour before first contact (hk 8916 study.target).
            target = hours[-1].high if box.sign == 1 else -hours[-1].low
            zones.append(
                _zone(
                    symbol,
                    "fvg",
                    formed,
                    box.sign,
                    Decimal(str(box.top)),
                    Decimal(str(box.bottom)),
                    Decimal(str(box.stop)),
                    target,
                )
            )
    return zones


def _zone(
    symbol: str,
    arm: Arm,
    formed: int,
    sign: int,
    top: Decimal,
    bottom: Decimal,
    stop: Decimal,
    target: Decimal | None,
) -> Zone:
    exclusion = None
    if sign < 0:
        exclusion = "skipped_spot_long_only"
    elif target is None:
        exclusion = "no_target"
    elif target <= top:
        exclusion = "target_not_above_box"
    return Zone(
        symbol=symbol,
        arm=arm,
        formed=formed,
        sign=sign,
        top=top,
        mid=(top + bottom) / 2,
        bottom=bottom,
        stop=stop,
        t1=target,
        exclusion=exclusion,
    )


def decide(
    bar: Bar,
    *,
    expiry: int,
    first_fill: int | None,
    stop: Decimal,
    target: Decimal,
    after_t1: bool,
) -> Trigger | None:
    """Stop beats a target, including the first fill minute."""
    if bar.low <= stop:
        return "stop"
    if first_fill is not None and first_fill < bar.start + (MINUTE if after_t1 else 0):
        if bar.high >= target:
            return "t2" if after_t1 else "t1"
    if bar.start + MINUTE >= expiry:
        return "expiry"
    return None


def modeled_price(trigger: Trigger, bar: Bar, level: Decimal) -> Decimal:
    if trigger == "expiry":
        return bar.close
    return min(level, bar.open) if trigger == "stop" else max(level, bar.open)

"""Frozen conditions input and the JSON report of the add-on arm retrospective."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.retro_v1.envelope import read_snapshot
from app.services.upbit_addon_arm_retro import rules
from app.services.upbit_addon_arm_retro.reader import (
    RealFill,
    read_bars,
    read_real_fills,
)

SYMBOLS: Final = ("KRW-BTC", "KRW-ETH", "KRW-XRP", "KRW-SOL", "KRW-LINK")
REPORT_SCHEMA: Final = "upbit-addon-arm-retro/v1"


def _exact(value: Any) -> Any:
    if not isinstance(value, str):
        raise ValueError("prices and amounts must be decimal strings")
    return value


Positive = Annotated[Decimal, BeforeValidator(_exact), Field(gt=0, allow_inf_nan=False)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ZoneInput(_Strict):
    low: Positive
    high: Positive

    @model_validator(mode="after")
    def _ordered(self) -> ZoneInput:
        if self.low > self.high:
            raise ValueError("zone low must not be above zone high")
        return self


class CoinInput(_Strict):
    amount_krw: Positive
    recovery_line: Positive
    first_zone: ZoneInput
    day_low: Positive
    hold_off_line: Positive | None = None
    #: Part of the frozen table; echoed in the report, evaluated by no arm.
    second_zone: ZoneInput | None = None


class Conditions(_Strict):
    version: Literal["upbit-addon-arm-retro/conditions-v1"]
    source: str
    decided_at: AwareDatetime
    #: How long after a bar closes its receipt still counts for that decision.
    decision_lag_seconds: Annotated[int, Field(strict=True, ge=0, le=3600)]
    coins: dict[str, CoinInput]

    @field_validator("coins")
    @classmethod
    def _all_five(cls, value: dict[str, CoinInput]) -> dict[str, CoinInput]:
        if set(value) != set(SYMBOLS):
            raise ValueError(f"coins must be exactly {', '.join(SYMBOLS)}")
        return value

    def plan(self, symbol: str) -> rules.CoinPlan:
        coin = self.coins[symbol]
        return rules.CoinPlan(
            symbol=symbol,
            amount_krw=coin.amount_krw,
            recovery_line=coin.recovery_line,
            first_zone=rules.Zone(coin.first_zone.low, coin.first_zone.high),
            day_low=coin.day_low,
            hold_off_line=coin.hold_off_line,
        )

    def window(
        self, start: datetime, end: datetime, evaluated_at: datetime
    ) -> rules.Window:
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("--from and --to need a UTC offset")
        if start >= end:
            raise ValueError("--from must be before --to")
        if start < self.decided_at:
            raise ValueError(
                "--from is before the conditions were decided (decided_at)"
            )
        return rules.Window(
            decided_at=self.decided_at,
            start=start,
            end=end,
            evaluated_at=evaluated_at,
            lag=timedelta(seconds=self.decision_lag_seconds),
        )


def _number(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _instant(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _measure(measure: rules.Measure) -> dict[str, Any]:
    return {
        "value": _number(measure.value),
        "pnl_krw": _number(measure.pnl_krw),
        "reason": measure.reason,
    }


def _drawdown(measure: rules.Measure) -> dict[str, Any]:
    return {"value": _number(measure.value), "reason": measure.reason}


def _arm(result: rules.ArmResult) -> dict[str, Any]:
    fill = result.fill
    return {
        "outcome": result.outcome,
        "reason": result.reason,
        "signal_time": _instant(result.signal_at),
        "recovery_closed_at": _instant(result.recovery_closed_at),
        "recovery_known_at": _instant(result.recovery_known_at),
        "event_minute": _instant(result.event_minute),
        "fill_price": None if fill is None else _number(fill.price),
        "fill_reference_price": None if fill is None else _number(fill.reference_price),
        "fill_basis": None if fill is None else fill.basis,
        "fill_missing_reason": None if fill is not None else "no_fill",
        "return_1h": _measure(result.return_1h),
        "return_24h": _measure(result.return_24h),
        "max_further_drawdown_24h": _drawdown(result.max_further_drawdown_24h),
    }


def _real_fill(fill: RealFill) -> dict[str, Any]:
    return {
        "outcome": "real_fill",
        "ledger_id": fill.ledger_id,
        "symbol": fill.symbol,
        "side": fill.side,
        "filled_at": _instant(fill.filled_at),
        "quantity": _number(fill.quantity),
        "price": _number(fill.price),
        "notional_krw": _number(fill.notional_krw),
        "fee_krw": _number(fill.fee_krw),
        "fee_missing_reason": None if fill.fee_krw is not None else "not_provided",
        "source": fill.source,
    }


def build_report(
    conditions: Conditions,
    window: rules.Window,
    bars: dict[str, dict[datetime, rules.Bar]],
    real_fills: Sequence[RealFill],
) -> dict[str, Any]:
    btc = conditions.plan(rules.BENCHMARK_SYMBOL)
    btc_bars = bars.get(rules.BENCHMARK_SYMBOL, {})
    coins = []
    for symbol in SYMBOLS:
        plan = conditions.plan(symbol)
        own = bars.get(symbol, {})
        coins.append(
            {
                "symbol": symbol,
                "amount_krw": _number(plan.amount_krw),
                "conditions": conditions.coins[symbol].model_dump(mode="json"),
                "arms": {
                    "price_touch": _arm(rules.price_touch(plan, own, window)),
                    "recovery_retest": _arm(
                        rules.recovery_retest(plan, own, btc, btc_bars, window)
                    ),
                    "cash": _arm(rules.cash()),
                },
            }
        )
    return {
        "schema": REPORT_SCHEMA,
        "conditions_source": conditions.source,
        "window": {
            "decided_at": _instant(window.decided_at),
            "from": _instant(window.start),
            "to": _instant(window.end),
            "evaluated_at": _instant(window.evaluated_at),
            "decision_lag_seconds": int(window.lag.total_seconds()),
        },
        "assumptions": {
            "fee_rate_per_side": _number(rules.FEE_RATE_PER_SIDE),
            "slippage_ticks_per_side": rules.SLIPPAGE_TICKS_PER_SIDE,
            "virtual_fill": "a bar touching a price; never a real fill",
        },
        "coins": coins,
        "real_fills": {
            "state": "present" if real_fills else "none",
            "rows": [_real_fill(fill) for fill in real_fills],
        },
    }


async def read_report(
    db: AsyncSession, conditions: Conditions, window: rules.Window
) -> dict[str, Any]:
    """Read one ``REPEATABLE READ READ ONLY`` snapshot and evaluate the arms."""
    async with read_snapshot(db):
        bars = await read_bars(
            db,
            SYMBOLS,
            start=rules.floor_fifteen(window.decided_at),
            end=window.end + max(rules.HORIZONS),
            evaluated_at=window.evaluated_at,
        )
        fills = await read_real_fills(
            db,
            SYMBOLS,
            start=window.start,
            end=min(window.end, window.evaluated_at),
        )
        # ORM rows expire when the transaction closes; build inside it.
        return build_report(conditions, window, bars, fills)

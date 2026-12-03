"""Data-only operator watchlist and strategy lifecycle for hk 7454."""

import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import KR_SHORT_CODE, to_db_symbol, to_upbit_symbol

Market = Literal["kr", "us", "upbit", "binance", "us_day"]
Side = Literal["buy", "sell", "both"]
Stage = Literal[
    "backtest_passed", "mock_running", "live_candidate", "live", "paused", "retired"
]

DEFAULT_SYMBOL_BUDGET_KRW = Decimal("1500000")
MARKET_BUDGET_KRW = Decimal("3000000")


def watchlist_symbol(market: Market, value: str) -> str:
    symbol = value.strip().upper()
    if market == "upbit":
        symbol = to_upbit_symbol(symbol)
        pattern = r"(KRW|BTC|USDT)-[A-Z0-9]+"
    elif market in {"us", "us_day"}:
        symbol = to_db_symbol(symbol)
        pattern = r"[A-Z0-9]+(\.[A-Z0-9]+)*"
    elif market == "kr":
        pattern = KR_SHORT_CODE
    else:
        pattern = r"[A-Z0-9]+"
    if len(symbol) > 64 or not re.fullmatch(pattern, symbol):
        raise ValueError(f"invalid symbol for market {market}")
    return symbol


class WatchEntry(BaseModel):
    budget_krw: Decimal = Field(DEFAULT_SYMBOL_BUDGET_KRW, gt=0, le=MARKET_BUDGET_KRW)
    allowed_side: Side = "both"
    max_buy_price: Decimal | None = Field(None, gt=0)
    min_sell_price: Decimal | None = Field(None, gt=0)


class StrategyBudget(BaseModel):
    currency: Literal["KRW", "USDT"]
    amount: Decimal = Field(gt=0)


class StrategyMetrics(BaseModel):
    profit_factor_after_cost: Decimal | None = Field(None, ge=0)
    trades: int | None = Field(None, ge=0)
    expectancy_after_cost: Decimal | None = None
    max_drawdown: Decimal | None = Field(None, ge=0)
    missed_opportunities: int | None = Field(None, ge=0)
    backtest_bundles: int = Field(0, ge=0)
    passed_backtest_bundles: int = Field(0, ge=0)
    mock_round_trip_succeeded: bool = False
    # Provenance and cost-after net for the 8223 CLI. Stored in metrics jsonb only;
    # enforce_strategy_promotion does not read these keys.
    net_after_costs: Decimal | None = None
    evidence_source: Literal["tradingview", "at_replay"] | None = None
    budget: StrategyBudget | None = None


def backtest_passed(metrics: StrategyMetrics) -> bool:
    return (
        metrics.profit_factor_after_cost is not None
        and metrics.profit_factor_after_cost >= Decimal("1.2")
        and metrics.trades is not None
        and metrics.trades >= 100
        and 0 < metrics.backtest_bundles
        and metrics.backtest_bundles <= metrics.passed_backtest_bundles * 2
        and metrics.passed_backtest_bundles <= metrics.backtest_bundles
    )


def qualifies_for_live_candidate(metrics: StrategyMetrics) -> bool:
    return backtest_passed(metrics) or (
        metrics.mock_round_trip_succeeded
        and metrics.expectancy_after_cost is not None
        and metrics.expectancy_after_cost > 0
    )


class StrategyEvent(BaseModel):
    strategy_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=128)
    code_sha: str = Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")
    markets: list[Market] = Field(min_length=1, max_length=5)
    price_inputs: list[str]
    non_price_inputs: list[str]
    stage: Stage
    evidence_refs: list[str] = Field(min_length=1)
    metrics: StrategyMetrics
    live_decision_ref: str | None = None


async def append_strategy_event(
    db: AsyncSession, event: StrategyEvent, *, operator_write: bool = False
) -> int:
    """Append inside a caller-owned transaction using PostgreSQL READ COMMITTED."""
    if len(set(event.markets)) != len(event.markets):
        raise ValueError("strategy markets must be unique")
    if any(
        not ref or any(char.isspace() for char in ref) for ref in event.evidence_refs
    ):
        raise ValueError("evidence refs must be hk document keys")
    if event.stage == "backtest_passed" and not backtest_passed(event.metrics):
        raise ValueError("backtest pass requires qualifying evidence")
    if event.stage == "live_candidate" and not qualifies_for_live_candidate(
        event.metrics
    ):
        raise ValueError("live candidacy requires qualifying evidence")

    if not operator_write:
        return (
            await db.execute(
                text(
                    "SELECT public.append_non_live_strategy_event(CAST(:event AS jsonb))"
                ),
                {"event": event.model_dump_json()},
            )
        ).scalar_one()

    return (
        await db.execute(
            text("""
                INSERT INTO public.strategy_stage_events
                  (strategy_id, code_sha, markets, price_inputs, non_price_inputs,
                   stage, evidence_refs, metrics, live_decision_ref)
                VALUES (:strategy_id, :code_sha, :markets, :price_inputs, :non_price_inputs,
                        :stage, :evidence_refs, CAST(:metrics AS jsonb), :live_decision_ref)
                RETURNING version
            """),
            {**event.model_dump(), "metrics": event.metrics.model_dump_json()},
        )
    ).scalar_one()


async def record_strategy_approval(
    db: AsyncSession,
    *,
    request_id: str,
    strategy_id: str,
    action: Literal["approve", "pause"],
    code_sha: str,
    market: Market,
    operator_email: str,
) -> dict:
    """Append the approval row and its registry event in one transaction.

    The database function returns ``{"refused": code}`` before any write, or the
    approval. The caller owns commit and rollback.
    """
    return (
        await db.execute(
            text("""
                SELECT review.record_strategy_approval(
                    :request_id, :strategy_id, :action, :code_sha, :market, :operator_email)
            """),
            {
                "request_id": request_id,
                "strategy_id": strategy_id,
                "action": action,
                "code_sha": code_sha,
                "market": market,
                "operator_email": operator_email,
            },
        )
    ).scalar_one()


async def strategy_rows(db: AsyncSession, market: Market | None) -> list[dict]:
    """Every strategy's latest event with its full history, newest first."""
    rows = await db.execute(
        text("""
            SELECT c.strategy_id, c.stage, c.code_sha, c.markets, c.price_inputs,
                   c.non_price_inputs, c.version,
                   (SELECT jsonb_agg(to_jsonb(e) - 'strategy_id' ORDER BY e.version DESC)
                    FROM public.strategy_stage_events e
                    WHERE e.strategy_id = c.strategy_id) AS history
            FROM public.strategy_registry_current c
            WHERE CAST(:market AS text) IS NULL OR CAST(:market AS text) = ANY (c.markets)
            ORDER BY c.strategy_id
        """),
        {"market": market},
    )
    return [dict(row) for row in rows.mappings()]


async def watchlist_rows(
    db: AsyncSession,
    market: Market,
    *,
    history: bool = False,
    symbol: str | None = None,
) -> list[dict]:
    table = "operator_watchlist_history" if history else "operator_watchlist_current"
    by_symbol = "AND symbol = :symbol" if symbol is not None else ""
    ordering = "version DESC" if history else "symbol"
    rows = await db.execute(
        text(
            f"SELECT * FROM public.{table} WHERE market = :market {by_symbol} ORDER BY {ordering}"
        ),
        {"market": market, "symbol": symbol},
    )
    return [dict(row) for row in rows.mappings()]


def require_operator(actor: str) -> None:
    if not re.fullmatch(r"operator:[^\s:]+", actor):
        raise ValueError("actor must be operator:<name>")


async def change_watchlist(
    db: AsyncSession,
    market: Market,
    symbol: str,
    entry: WatchEntry | None,
    *,
    actor: str,
    reason: str,
    commit: bool,
) -> dict:
    """Plan or append one revision. The caller owns commit and rollback."""
    require_operator(actor)
    if not reason.strip():
        raise ValueError("reason is required")
    symbol = watchlist_symbol(market, symbol)
    if commit:
        isolation = await db.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise ValueError("watchlist writes require READ COMMITTED")
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7454))"),
            {"key": f"watchlist:{market}"},
        )
    new_budget = entry.budget_krw if entry else Decimal(0)
    if entry is None:
        rows = await watchlist_rows(db, market, symbol=symbol)
        if not rows:
            raise ValueError("symbol is not on the current watchlist")
        entry = WatchEntry.model_validate(rows[0])
    total = (
        await db.execute(
            text("""
                SELECT COALESCE(SUM(budget_krw), 0) + CAST(:new_budget AS numeric)
                FROM public.operator_watchlist_current
                WHERE market = :market AND symbol <> :symbol
            """),
            {"market": market, "symbol": symbol, "new_budget": new_budget},
        )
    ).scalar_one()
    if total > MARKET_BUDGET_KRW:
        raise ValueError(f"market budget {total} KRW exceeds {MARKET_BUDGET_KRW} KRW")
    revision = {
        **entry.model_dump(),
        "market": market,
        "symbol": symbol,
        "actor": actor,
        "reason": reason.strip(),
        "removed": new_budget == 0,
    }
    if commit:
        revision = dict(
            (
                await db.execute(
                    text("""
                        INSERT INTO public.operator_watchlist_history
                          (market, symbol, budget_krw, allowed_side, max_buy_price,
                           min_sell_price, actor, reason, removed)
                        VALUES (:market, :symbol, :budget_krw, :allowed_side, :max_buy_price,
                                :min_sell_price, :actor, :reason, :removed)
                        RETURNING *
                    """),
                    revision,
                )
            )
            .mappings()
            .one()
        )
    return {"preview": not commit, "market_total_krw": total, "revision": revision}

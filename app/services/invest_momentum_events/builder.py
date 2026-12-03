from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.services.invest_momentum_events.models import (
    MomentumEventUpsert,
    ThemeEventUpsert,
)
from app.services.naver_stock.parser import (
    parse_domestic_stock_default,
    parse_upjong_theme_list,
)


class NaverMomentumFetcher(Protocol):
    async def fetch_domestic_stock_default(self, **kwargs): ...
    async def fetch_market_theme_list(self, **kwargs): ...
    async def fetch_market_upjong_list(self, **kwargs): ...


@dataclass(frozen=True)
class BuildPlan:
    trade_types: tuple[str, ...] = ("KRX",)
    market_types: tuple[str, ...] = ("ALL",)
    order_types: tuple[str, ...] = ("up", "quantTop", "priceTop", "searchTop")
    theme_sort_types: tuple[str, ...] = ("changeRate",)
    page_size: int = 50


@dataclass(frozen=True)
class BuildPayloads:
    momentum: tuple[MomentumEventUpsert, ...]
    themes: tuple[ThemeEventUpsert, ...]
    counts_by_surface: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def _ensure_aware(ts: dt.datetime) -> dt.datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=dt.UTC)
    return ts


def _unsupported_upstream_warning(surface: str, error: Exception) -> str | None:
    """Return a warning when Naver rejects a volatile request combination.

    Naver's revamped stock endpoints are source candidates, not stable contracts.
    Known unsupported query combinations (for example NXT + priceTop) currently
    return HTTP 400.  Treat only 400/404 as skip-worthy; timeouts, 5xx, and
    transport errors should still fail the build so operators notice outages.
    """
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    status_code = error.response.status_code
    if status_code not in {400, 404}:
        return None
    return f"skipped unsupported Naver surface {surface}: HTTP {status_code}"


async def _fetch_or_skip(
    fetch_call, *, surface: str, warnings: list[str]
) -> Any | None:
    try:
        return await fetch_call()
    except Exception as exc:
        warning = _unsupported_upstream_warning(surface, exc)
        if warning is None:
            raise
        warnings.append(warning)
        return None


def momentum_upsert_from_row(
    row: Any,
    *,
    snapshot_at: dt.datetime,
    trading_date: dt.date,
    trade_type: str,
    market_type: str,
    order_type: str,
    source: str = "naver_stock",
    surface: str = "domestic_market_stock_default",
    first_received_at: dt.datetime | None = None,
) -> MomentumEventUpsert:
    """One parsed Naver stock row -> snapshot payload (shared with hk 6154).

    ``first_received_at`` is our receipt time of the surface (hk 8203). Callers
    that leave it ``None`` keep the previous payload shape.
    """
    return MomentumEventUpsert(
        snapshot_at=snapshot_at,
        trading_date=trading_date,
        surface=surface,
        source=source,
        trade_type=trade_type,
        market_type=market_type,
        order_type=order_type,
        rank=row.rank or 0,
        symbol=row.symbol,
        name=row.name,
        price=row.price,
        change_amount=row.change_amount,
        change_rate=row.change_rate,
        volume=row.volume,
        trade_value=row.trade_value,
        market_cap=row.market_cap,
        first_received_at=first_received_at,
        raw_payload=row.raw_payload,
    )


async def build_payloads_from_naver(
    fetcher: NaverMomentumFetcher,
    *,
    plan: BuildPlan | None = None,
    snapshot_at: dt.datetime | None = None,
    today: dt.date | None = None,
) -> BuildPayloads:
    plan = plan or BuildPlan()
    snapshot = _ensure_aware(snapshot_at or dt.datetime.now(dt.UTC))
    trading_date = today or snapshot.date()
    warnings: list[str] = []
    counts: Counter[str] = Counter()
    momentum: list[MomentumEventUpsert] = []
    themes: list[ThemeEventUpsert] = []

    for trade_type in plan.trade_types:
        for market_type in plan.market_types:
            for order_type in plan.order_types:
                surface = f"stock:{trade_type}:{market_type}:{order_type}"
                payload = await _fetch_or_skip(
                    lambda trade_type=trade_type, market_type=market_type, order_type=order_type: (
                        fetcher.fetch_domestic_stock_default(
                            trade_type=trade_type,
                            market_type=market_type,
                            order_type=order_type,
                            start_idx=0,
                            page_size=plan.page_size,
                        )
                    ),
                    surface=surface,
                    warnings=warnings,
                )
                if payload is None:
                    counts[surface] += 0
                    continue
                parsed = parse_domestic_stock_default(payload)
                warnings.extend(parsed.warnings)
                for row in parsed.rows:
                    momentum.append(
                        momentum_upsert_from_row(
                            row,
                            snapshot_at=snapshot,
                            trading_date=trading_date,
                            trade_type=trade_type,
                            market_type=market_type,
                            order_type=order_type,
                        )
                    )
                counts[f"stock:{trade_type}:{market_type}:{order_type}"] += len(
                    parsed.rows
                )

    for sort_type in plan.theme_sort_types:
        theme_payload = await _fetch_or_skip(
            lambda sort_type=sort_type: fetcher.fetch_market_theme_list(
                sort_type=sort_type, start_idx=0, page_size=min(plan.page_size, 100)
            ),
            surface=f"theme:{sort_type}",
            warnings=warnings,
        )
        if theme_payload is None:
            counts[f"theme:{sort_type}"] += 0
        else:
            parsed_themes = parse_upjong_theme_list(theme_payload, event_kind="theme")
            warnings.extend(parsed_themes.warnings)
            for row in parsed_themes.rows:
                themes.append(
                    ThemeEventUpsert(
                        snapshot_at=snapshot,
                        trading_date=trading_date,
                        surface="market_theme_list",
                        event_kind="theme",
                        source_event_key=f"theme:{row.source_key}:{sort_type}:ALL",
                        naver_theme_no=row.naver_theme_no,
                        name=row.name,
                        sort_type=sort_type,
                        rank=row.rank,
                        market_type="ALL",
                        change_rate=row.change_rate,
                        trade_value=row.trade_value,
                        market_cap=row.market_cap,
                        stock_count=row.stock_count,
                        leader_symbols=list(row.leader_symbols),
                        raw_payload=row.raw_payload,
                    )
                )
            counts[f"theme:{sort_type}"] += len(parsed_themes.rows)

        upjong_payload = await _fetch_or_skip(
            lambda sort_type=sort_type: fetcher.fetch_market_upjong_list(
                sort_type=sort_type, start_idx=0, page_size=min(plan.page_size, 100)
            ),
            surface=f"upjong:{sort_type}",
            warnings=warnings,
        )
        if upjong_payload is None:
            counts[f"upjong:{sort_type}"] += 0
        else:
            parsed_upjong = parse_upjong_theme_list(upjong_payload, event_kind="upjong")
            warnings.extend(parsed_upjong.warnings)
            for row in parsed_upjong.rows:
                themes.append(
                    ThemeEventUpsert(
                        snapshot_at=snapshot,
                        trading_date=trading_date,
                        surface="market_upjong_list",
                        event_kind="upjong",
                        source_event_key=f"upjong:{row.source_key}:{sort_type}:ALL",
                        naver_upjong_code=row.naver_upjong_code,
                        name=row.name,
                        sort_type=sort_type,
                        rank=row.rank,
                        market_type="ALL",
                        change_rate=row.change_rate,
                        trade_value=row.trade_value,
                        market_cap=row.market_cap,
                        stock_count=row.stock_count,
                        leader_symbols=list(row.leader_symbols),
                        raw_payload=row.raw_payload,
                    )
                )
            counts[f"upjong:{sort_type}"] += len(parsed_upjong.rows)

    return BuildPayloads(
        momentum=tuple(momentum),
        themes=tuple(themes),
        counts_by_surface=dict(counts),
        warnings=tuple(warnings),
    )

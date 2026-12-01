"""Plan and apply a complete Naver KR industry snapshot."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_symbol_universe import KRSymbolUniverse
from app.models.symbol_sectors import SymbolSector
from app.services.kr_short_credit.universe import load_active_common_stock_symbols
from app.services.kr_symbol_sectors import Industry
from app.services.symbol_sectors_service import (
    assign_symbol_sector,
    get_or_create_sector,
)

SOURCE = "naver_upjong"


@dataclass(frozen=True, slots=True)
class KRSectorSyncPlan:
    summary: dict[str, int | float]
    members: dict[str, str]
    changed_symbols: tuple[str, ...]


async def plan_kr_symbol_sectors_sync(
    session: AsyncSession,
    *,
    industries_count: int,
    members: dict[str, Industry],
) -> KRSectorSyncPlan:
    """Read current universe/assignments and calculate counts without writing."""
    active_symbols = set(await load_active_common_stock_symbols(session))
    mapped_symbols = active_symbols.intersection(members)
    outside_symbols = set(members).difference(active_symbols)

    result = await session.execute(
        select(
            KRSymbolUniverse.symbol,
            SymbolSector.source,
            SymbolSector.source_key,
        )
        .outerjoin(SymbolSector, SymbolSector.id == KRSymbolUniverse.sector_id)
        .where(KRSymbolUniverse.symbol.in_(sorted(mapped_symbols)))
    )
    current = {
        symbol: (source, source_key) for symbol, source, source_key in result.all()
    }
    changed_symbols = tuple(
        symbol
        for symbol in sorted(mapped_symbols)
        if current.get(symbol) != (SOURCE, str(members[symbol].no))
    )
    summary: dict[str, int | float] = {
        "industries": industries_count,
        "members": len(members),
        "mapped_members": len(mapped_symbols),
        "active_kr_universe": len(active_symbols),
        "coverage_pct": (
            round(len(mapped_symbols) * 100 / len(active_symbols), 2)
            if active_symbols
            else 0.0
        ),
        "outside_universe": len(outside_symbols),
        "changed_assignments": len(changed_symbols),
        "unmapped_active_symbols": len(active_symbols.difference(members)),
    }
    return KRSectorSyncPlan(
        summary=summary,
        members=members,
        changed_symbols=changed_symbols,
    )


async def apply_kr_symbol_sectors_sync(
    session: AsyncSession,
    *,
    plan: KRSectorSyncPlan,
) -> None:
    """Write planned changes through the symbol-sector service only."""
    sectors = {industry.no: industry for industry in plan.members.values()}
    sector_ids: dict[str, int] = {}
    for industry_no, industry in sorted(sectors.items()):
        sector_ids[str(industry_no)] = await get_or_create_sector(
            session,
            market="kr",
            source=SOURCE,
            source_key=str(industry_no),
            name_kr=industry.name,
        )
    for symbol in plan.changed_symbols:
        await assign_symbol_sector(
            session,
            market="kr",
            symbol=symbol,
            sector_id=sector_ids[str(plan.members[symbol].no)],
        )

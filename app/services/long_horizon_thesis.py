"""Append-only operator theses, scoped to a held account and instrument."""

import re
from collections.abc import Collection
from datetime import date, datetime
from decimal import Decimal

import sqlalchemy as sa
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.services.level_plans.vocabulary import EQUITY_MARKETS, SYMBOL_PATTERN

STRATEGY_ID = "long_horizon.thesis.v1"
THESIS_MARKETS = (*sorted(EQUITY_MARKETS), "upbit")

THESES = sa.Table(
    "long_horizon_theses",
    sa.MetaData(),
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("account_ref", sa.Text, nullable=False),
    sa.Column("market", sa.Text, nullable=False),
    sa.Column("symbol", sa.Text, nullable=False),
    sa.Column("thesis", sa.Text, nullable=False),
    sa.Column("invalidate_at_or_below", sa.Numeric),
    sa.Column("invalidate_at_or_above", sa.Numeric),
    sa.Column("non_price_invalidation", sa.Text),
    sa.Column("non_price_invalidated", sa.Boolean, nullable=False),
    sa.Column("next_review_date", sa.Date, nullable=False),
    sa.Column("recorded_by", sa.Text, nullable=False),
    sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.clock_timestamp(),
    ),
    schema="review",
)


class ThesisInput(BaseModel, str_strip_whitespace=True):
    account_ref: str = Field(
        pattern=r"^(?:[a-z][a-z0-9_-]*:[0-9a-f]{16}|acct_[0-9a-f]{32})$",
        max_length=128,
    )
    market: str
    symbol: str
    thesis: str = Field(min_length=1)
    invalidate_at_or_below: Decimal | None = Field(default=None, gt=0)
    invalidate_at_or_above: Decimal | None = Field(default=None, gt=0)
    non_price_invalidation: str | None = Field(default=None, min_length=1)
    non_price_invalidated: bool = False
    next_review_date: date
    recorded_by: str = Field(pattern=r"^operator:\S+$", max_length=128)

    @model_validator(mode="after")
    def check_scope_and_conditions(self):
        if self.market not in THESIS_MARKETS:
            raise ValueError("unsupported_thesis_market")
        self.symbol = self.symbol.upper()
        if self.market in EQUITY_MARKETS:
            self.symbol = to_db_symbol(self.symbol)
        if not re.fullmatch(SYMBOL_PATTERN[self.market], self.symbol):
            raise ValueError("invalid_market_symbol")
        low, high = self.invalidate_at_or_below, self.invalidate_at_or_above
        if low is not None and high is not None and low >= high:
            raise ValueError("overlapping_price_conditions")
        if self.non_price_invalidated and not self.non_price_invalidation:
            raise ValueError("missing_non_price_condition")
        if low is None and high is None and self.non_price_invalidation is None:
            raise ValueError("missing_invalidation_condition")
        return self


class Thesis(ThesisInput):
    id: int
    created_at: datetime

    def review_reason(self, close: Decimal | None, session: date) -> str:
        if self.non_price_invalidated:
            return "non_price_invalidated"
        if close is not None and (
            (
                self.invalidate_at_or_below is not None
                and close <= self.invalidate_at_or_below
            )
            or (
                self.invalidate_at_or_above is not None
                and close >= self.invalidate_at_or_above
            )
        ):
            return "price_invalidated"
        if session >= self.next_review_date:
            return "review_due"
        if close is None and (
            self.invalidate_at_or_below is not None
            or self.invalidate_at_or_above is not None
        ):
            return "close_unavailable"
        return "thesis_intact"


async def append_thesis(db: AsyncSession, thesis: ThesisInput) -> Thesis:
    result = await db.execute(
        sa.insert(THESES).values(**thesis.model_dump()).returning(THESES)
    )
    return Thesis.model_validate(result.mappings().one())


async def latest_theses(
    db: AsyncSession,
    cutoff: datetime,
    *,
    market: str | None = None,
    account_refs: Collection[str] | None = None,
    symbols: Collection[str] | None = None,
) -> list[Thesis]:
    scope = (THESES.c.account_ref, THESES.c.market, THESES.c.symbol)
    query = (
        sa.select(THESES)
        .where(THESES.c.created_at <= cutoff)
        .distinct(*scope)
        .order_by(*scope, THESES.c.created_at.desc(), THESES.c.id.desc())
    )
    if market is not None:
        query = query.where(THESES.c.market == market)
    if account_refs is not None:
        query = query.where(THESES.c.account_ref.in_(sorted(account_refs)))
    if symbols is not None:
        query = query.where(THESES.c.symbol.in_(sorted(symbols)))
    return [Thesis.model_validate(row) for row in (await db.execute(query)).mappings()]

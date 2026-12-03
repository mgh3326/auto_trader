"""Storage for the KIS US day-market shadow account."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KisUsDayShadowMandate(Base):
    __tablename__ = "kis_us_day_shadow_mandates"
    __table_args__ = (
        CheckConstraint(
            "((terms->>'account') = 'kis_live_us_day' AND "
            "(terms->>'execution_mode') = 'shadow') IS TRUE",
            name="scope",
        ),
        {"schema": "review"},
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    sleeve_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review.strategy_sleeves.id", ondelete="RESTRICT")
    )
    terms: Mapped[dict[str, Any]] = mapped_column(JSONB)


class KisUsDayShadowIntent(Base):
    __tablename__ = "kis_us_day_shadow_intents"
    __table_args__ = (
        CheckConstraint(
            "((terms->>'schema_version') = '4' AND "
            "(terms->>'account') = 'kis_live_us_day' AND "
            "(terms->>'venue') = 'kis_us_day' AND "
            "(terms->>'execution_mode') = 'shadow') IS TRUE",
            name="scope",
        ),
        {"schema": "review"},
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    mandate_id: Mapped[UUID] = mapped_column(
        ForeignKey("review.kis_us_day_shadow_mandates.id", ondelete="RESTRICT")
    )
    terms: Mapped[dict[str, Any]] = mapped_column(JSONB)


class KisUsDayShadowChild(Base):
    __tablename__ = "kis_us_day_shadow_children"
    __table_args__ = (
        CheckConstraint("status IN ('shadowed', 'refused')", name="status"),
        CheckConstraint("(status = 'refused') = (reason IS NOT NULL)", name="reason"),
        CheckConstraint(
            "(status = 'refused' AND result IS NULL) OR "
            "(status = 'shadowed' AND "
            '(result @> \'{"shadow": true, "sent": false}\'::jsonb) IS TRUE '
            "AND NOT (result ? 'broker_order_id'))",
            name="result",
        ),
        Index("ix_kis_us_day_shadow_children_intent", "intent_id"),
        {"schema": "review"},
    )

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    intent_id: Mapped[UUID] = mapped_column(
        ForeignKey("review.kis_us_day_shadow_intents.id", ondelete="RESTRICT")
    )
    digest: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True))

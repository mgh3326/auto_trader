"""Candidate state for the Binance Spot Demo zone ladder."""

from sqlalchemy import Boolean, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ZoneLadderCandidate(Base):
    __tablename__ = "zone_ladder_mock_candidates"
    __table_args__ = (
        Index(
            "uq_zone_ladder_mock_active_symbol",
            "account_ref",
            "symbol",
            unique=True,
            postgresql_where=text("active"),
        ),
        {"schema": "review"},
    )

    account_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    candidate_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[dict] = mapped_column(JSONB)

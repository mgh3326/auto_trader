"""Persist the candidate before any order claim. Orders belong to the recorder."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.models.zone_ladder_mock import ZoneLadderCandidate

from .core import Trigger, Zone


class Leg(BaseModel, frozen=True):
    name: str
    side: Literal["buy", "sell"]
    qty: Decimal
    price: Decimal
    tif: Literal["GTC", "IOC"] = "GTC"


class Episode(BaseModel):
    zone: Zone
    status: str = "active"
    cursor: int
    legs: list[Leg] = Field(default_factory=list)
    target: Decimal | None = None
    contact_hour: int | None = None
    hour_high: Decimal | None = None
    trigger: Trigger | None = None
    trigger_price: Decimal | None = None
    trigger_minute: int | None = None
    shortage_minute: int | None = None
    average: Decimal | None = None
    first_exit_qty: Decimal | None = None
    t1_done: bool = False
    t1_refusal: str | None = None
    t1_bar: tuple[Decimal, Decimal] | None = None
    expiry_close: Decimal | None = None
    contact_done: bool = False
    research_done: bool = False
    ob_state: str | None = None
    contact: dict[str, int] = Field(default_factory=dict)
    data_issue: str | None = None
    dust: Decimal | None = None
    dust_reason: str | None = None
    dust_price: Decimal | None = None
    net_r: Decimal | None = None
    research_r: Decimal | None = None

    @property
    def reporting_pending(self) -> bool:
        return not self.contact_done or bool(self.legs and not self.research_done)

    @property
    def active(self) -> bool:
        return self.status == "active"


class Journal:
    def __init__(self, sessions):
        self.sessions = sessions

    async def list(
        self, account_ref: str, *, since: int | None = None
    ) -> list[Episode]:
        async with self.sessions() as session:
            query = select(ZoneLadderCandidate.payload).where(
                ZoneLadderCandidate.account_ref == account_ref
            )
            if since is not None:
                query = query.where(
                    or_(
                        ZoneLadderCandidate.active,
                        ZoneLadderCandidate.payload["contact_done"]
                        .as_boolean()
                        .is_not(True),
                        and_(
                            func.jsonb_array_length(ZoneLadderCandidate.payload["legs"])
                            > 0,
                            ZoneLadderCandidate.payload["research_done"]
                            .as_boolean()
                            .is_not(True),
                        ),
                        ZoneLadderCandidate.payload["zone"]["formed"].as_integer()
                        >= since,
                    )
                )
            return [
                Episode.model_validate(row)
                for row in (await session.scalars(query)).all()
            ]

    async def save(self, account_ref: str, episode: Episode) -> None:
        values = {
            "account_ref": account_ref,
            "candidate_key": episode.zone.key,
            "symbol": episode.zone.symbol,
            "active": episode.active,
            "payload": episode.model_dump(mode="json"),
        }
        async with self.sessions() as session, session.begin():
            await session.execute(
                insert(ZoneLadderCandidate)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["account_ref", "candidate_key"],
                    set_={"active": values["active"], "payload": values["payload"]},
                )
            )

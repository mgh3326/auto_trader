"""Fillwire ingest for the append-only Binance live fill evidence table."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_db
from app.services.brokers.binance.live_fills.attribution import (
    attribute,
    read_pilot_orders,
)
from app.services.brokers.binance.live_fills.collector import exact, token
from app.services.brokers.binance.live_fills.types import Fill, Product
from app.services.brokers.binance.live_fills.writer import fill_exists, insert_fill
from app.services.brokers.binance.usdm_live_pilot.signing import ReadinessError

router = APIRouter(prefix="/trading", tags=["binance-live-fills-ingest"])

HexDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
TradeID = Annotated[int, Field(ge=0, lt=2**63)]
Timestamp = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$"
    ),
]


_TIMESTAMP_ADAPTER = TypeAdapter(AwareDatetime)


class IngestFill(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    account_fingerprint: HexDigest
    product: Product
    symbol: str
    trade_id: TradeID
    order_id: TradeID
    client_order_id: Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")] | None
    side: Literal["BUY", "SELL"]
    price: str
    qty: str
    quote_qty: str
    commission: str
    commission_asset: str
    is_maker: bool
    realized_pnl: str | None
    position_side: Literal["BOTH", "LONG", "SHORT"] | None
    trade_time: Timestamp
    received_at: Timestamp
    raw_sha256: HexDigest

    @model_validator(mode="after")
    def validate_product_fields(self) -> "IngestFill":
        usdm = self.product == "usdm"
        if usdm != (self.realized_pnl is not None) or usdm != (
            self.position_side is not None
        ):
            raise ValueError("invalid product fields")
        return self

    def to_fill(self) -> Fill:
        symbol = token(self.symbol)
        if symbol != symbol.upper():
            raise ValueError("invalid symbol case")
        price = exact(self.price)
        qty = exact(self.qty)
        if price <= 0 or qty <= 0:
            raise ValueError("nonpositive execution price or quantity")
        return Fill(
            account_fingerprint=self.account_fingerprint,
            product=self.product,
            symbol=symbol,
            trade_id=self.trade_id,
            order_id=self.order_id,
            client_order_id=self.client_order_id,
            side=self.side,
            price=price,
            qty=qty,
            quote_qty=exact(self.quote_qty),
            commission=exact(self.commission),
            commission_asset=token(self.commission_asset),
            is_maker=self.is_maker,
            realized_pnl=exact(self.realized_pnl)
            if self.realized_pnl is not None
            else None,
            position_side=self.position_side,
            trade_time=_TIMESTAMP_ADAPTER.validate_python(self.trade_time),
            first_received_at=_TIMESTAMP_ADAPTER.validate_python(self.received_at),
            origin="unknown",
            raw_sha256=self.raw_sha256,
        )


class IngestRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_run_id: str
    fills: Annotated[list[Any], Field(min_length=1, max_length=200)]


class ItemResult(BaseModel):
    status: Literal["inserted", "unchanged", "rejected"]
    reason: str | None = None


class IngestResponse(BaseModel):
    results: list[ItemResult]


async def _ingest_fill(db: AsyncSession, raw_fill: object) -> ItemResult:
    try:
        fill = IngestFill.model_validate(raw_fill).to_fill()
    except ValueError:
        return ItemResult(status="rejected", reason="invalid_fill")

    if fill.account_fingerprint != settings.BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT:
        return ItemResult(status="rejected", reason="account_fingerprint_mismatch")

    try:
        async with db.begin_nested():
            if await fill_exists(db, fill):
                return ItemResult(status="unchanged")
            pilot = None
            if fill.product == "usdm":
                pilot = await read_pilot_orders(
                    db, fill.account_fingerprint, fill.symbol
                )
            inserted = await insert_fill(db, attribute(fill, pilot))
    except ReadinessError as exc:
        if str(exc) == "p4_claim_unresolved":
            return ItemResult(status="rejected", reason="attribution_pending")
        return ItemResult(status="rejected", reason="attribution_unavailable")
    except (SQLAlchemyError, OSError):
        return ItemResult(status="rejected", reason="storage_error")

    return ItemResult(status="inserted" if inserted else "unchanged")


@router.post("/api/binance-live-fills/ingest")
async def ingest_binance_live_fills(
    request: IngestRequest, db: Annotated[AsyncSession, Depends(get_db)]
) -> IngestResponse:
    results = [await _ingest_fill(db, raw_fill) for raw_fill in request.fills]
    await db.commit()
    return IngestResponse(results=results)

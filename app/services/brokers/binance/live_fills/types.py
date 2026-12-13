from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

Product = Literal["spot", "usdm"]
Origin = Literal["p4", "manual", "unknown"]


@dataclass(frozen=True, slots=True)
class Fill:
    account_fingerprint: str
    product: Product
    symbol: str
    trade_id: int
    order_id: int
    client_order_id: str | None
    side: str
    price: Decimal
    qty: Decimal
    quote_qty: Decimal
    commission: Decimal
    commission_asset: str
    is_maker: bool
    realized_pnl: Decimal | None
    position_side: str | None
    trade_time: datetime
    first_received_at: datetime
    origin: Origin
    raw_sha256: str

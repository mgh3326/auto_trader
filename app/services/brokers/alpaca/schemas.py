from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, StrictBool


class AccountSnapshot(BaseModel):
    id: str
    account_number: str | None = None
    buying_power: Decimal
    cash: Decimal
    portfolio_value: Decimal
    status: str
    trading_blocked: bool = False
    account_blocked: bool = False
    shorting_enabled: bool = False


class CashBalance(BaseModel):
    cash: Decimal
    buying_power: Decimal


class Position(BaseModel):
    asset_id: str
    symbol: str
    qty: Decimal
    qty_available: Decimal | None = None
    avg_entry_price: Decimal
    current_price: Decimal | None = None
    market_value: Decimal | None = None
    unrealized_pl: Decimal | None = None
    side: str


class Asset(BaseModel):
    id: str
    symbol: str
    name: str | None = None
    status: str
    tradable: bool
    asset_class: str = Field(alias="class", default="us_equity")
    min_order_size: Decimal | None = None
    min_trade_increment: Decimal | None = None
    shortable: bool = False
    easy_to_borrow: bool = False
    fractionable: bool = False

    model_config = {"populate_by_name": True}


class OrderRequest(BaseModel):
    symbol: str
    qty: Decimal | None = None
    notional: Decimal | None = None
    side: str
    type: str
    time_in_force: str
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    client_order_id: str | None = None
    # hk 6497: None is dropped by exclude_none, so the default body is unchanged.
    # Set to True only for an extended-hours limit DAY order.
    extended_hours: bool | None = None


class Order(BaseModel):
    id: str
    client_order_id: str | None = None
    symbol: str
    qty: Decimal | None = None
    notional: Decimal | None = None
    filled_qty: Decimal | None = None
    side: str
    type: str
    time_in_force: str
    status: str
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    filled_avg_price: Decimal | None = None
    submitted_at: datetime | None = None
    filled_at: datetime | None = None


class MarketClock(BaseModel):
    timestamp: datetime
    is_open: StrictBool


class Fill(BaseModel):
    id: str
    activity_type: str
    symbol: str | None = None
    qty: Decimal | None = None
    price: Decimal | None = None
    side: str | None = None
    transaction_time: datetime | None = None
    order_id: str | None = None
    cum_qty: Decimal | None = None
    leaves_qty: Decimal | None = None
    order_status: str | None = None


class AccountActivity(BaseModel):
    """A non-trade activity (``CFEE``/``FEE``), as received.

    Every value is kept raw and optional so one odd row cannot fail the read;
    the fee matcher parses it and refuses what it cannot prove.
    """

    id: str | None = None
    activity_type: str | None = None
    activity_sub_type: str | None = None
    date: str | None = None
    symbol: str | None = None
    qty: Any = None
    net_amount: Any = None
    currency: str | None = None
    status: str | None = None

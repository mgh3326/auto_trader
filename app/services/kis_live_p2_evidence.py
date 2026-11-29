"""Session deadlines and broker identity evidence for the KIS NXT P2 pilot."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
Session = Literal["nxt_pre", "nxt_after"]

_SESSIONS: dict[Session, tuple[time, time]] = {
    "nxt_pre": (time(8), time(8, 50)),
    "nxt_after": (time(15, 40), time(20)),
}


@dataclass(frozen=True, slots=True)
class SessionDeadlines:
    opens: datetime
    new_order_cutoff: datetime
    cancel_cutoff: datetime
    closes: datetime


def session_deadlines(session: Session, now: datetime) -> SessionDeadlines:
    if now.utcoffset() is None:
        raise ValueError("P2 requires a timezone-aware clock")
    trading_date = now.astimezone(KST).date()
    opens, ends = _SESSIONS[session]
    closes = datetime.combine(trading_date, ends, tzinfo=KST)
    return SessionDeadlines(
        opens=datetime.combine(trading_date, opens, tzinfo=KST),
        new_order_cutoff=closes - timedelta(minutes=15),
        cancel_cutoff=closes - timedelta(minutes=5),
        closes=closes,
    )


@dataclass(frozen=True, slots=True)
class OrderClaim:
    signal_id: str
    symbol: str
    side: Literal["buy", "sell"]
    price: int
    sent_from: datetime
    sent_through: datetime

    def __post_init__(self) -> None:
        if (
            self.sent_from.utcoffset() is None
            or self.sent_through.utcoffset() is None
            or self.sent_from > self.sent_through
        ):
            raise ValueError("P2 requires an ordered, timezone-aware claim interval")


@dataclass(frozen=True, slots=True)
class BrokerOrderIdentity:
    order_no: str
    branch_no: str


def _claim_fields(claim: OrderClaim) -> dict[str, str]:
    return {
        "pdno": claim.symbol,
        "sll_buy_dvsn_cd": "02" if claim.side == "buy" else "01",
        "ord_dvsn_cd": "00",
        "ord_qty": "1",
        "ord_unpr": str(claim.price),
        "excg_id_dvsn_cd": "NXT",
    }


def _is_original_order(row: dict[str, object]) -> bool:
    original = row.get("orgn_odno")
    return original is None or (
        isinstance(original, str) and not original.strip(" 0")
    )


def _row_ordered_at(row: dict[str, object]) -> datetime | None:
    order_date = row.get("ord_dt")
    order_time = row.get("ord_tmd")
    if (
        not isinstance(order_date, str)
        or len(order_date) != 8
        or not order_date.isascii()
        or not order_date.isdecimal()
        or not isinstance(order_time, str)
        or len(order_time) != 6
        or not order_time.isascii()
        or not order_time.isdecimal()
    ):
        return None
    try:
        return datetime.strptime(
            f"{order_date} {order_time}", "%Y%m%d %H%M%S"
        ).replace(tzinfo=KST)
    except ValueError:
        return None


def absence_proven(claim: OrderClaim, rows: list[dict[str, object]]) -> bool:
    """True when a complete daily-order read proves no order for this claim.

    A row is ruled out only by a *validated contradiction* — an expected
    field that is present, a non-empty string, and different — or by a
    readable order time outside the durable send window. A row with missing
    or unusable match fields, an unreadable time, or a time inside the
    window cannot be excluded: it may be this claim's order, so absence is
    not proven and the claim stays unresolved (hk 7436).
    """
    expected = _claim_fields(claim)
    sent_from = claim.sent_from.astimezone(KST).replace(microsecond=0)
    for raw in rows:
        row = {key.lower(): value for key, value in raw.items()}
        if not _is_original_order(row):
            continue
        contradictory = any(
            isinstance(value, str) and value != "" and value != expected[key]
            for key in expected
            for value in (row.get(key),)
        )
        if contradictory:
            continue
        ordered_at = _row_ordered_at(row)
        if ordered_at is None or sent_from <= ordered_at <= claim.sent_through:
            return False
    return True


def resolve_lost_ack(
    claim: OrderClaim, rows: list[dict[str, object]], *, complete: bool
) -> BrokerOrderIdentity | None:
    """Bind an original NXT order from complete daily-order readback."""
    if not complete:
        return None
    expected = _claim_fields(claim)
    sent_from = claim.sent_from.astimezone(KST).replace(microsecond=0)
    found: set[BrokerOrderIdentity] = set()
    for raw in rows:
        row = {key.lower(): value for key, value in raw.items()}
        if any(row.get(key) != value for key, value in expected.items()):
            continue
        original = row.get("orgn_odno")
        if original is not None and (
            not isinstance(original, str) or original.strip(" 0")
        ):
            continue
        order_date = row.get("ord_dt")
        order_time = row.get("ord_tmd")
        if (
            not isinstance(order_date, str)
            or len(order_date) != 8
            or not order_date.isascii()
            or not order_date.isdecimal()
            or not isinstance(order_time, str)
            or len(order_time) != 6
            or not order_time.isascii()
            or not order_time.isdecimal()
        ):
            return None
        try:
            ordered_at = datetime.strptime(
                f"{order_date} {order_time}", "%Y%m%d %H%M%S"
            ).replace(tzinfo=KST)
        except ValueError:
            # An otherwise matching row with unknown time prevents a unique match.
            return None
        if not sent_from <= ordered_at <= claim.sent_through:
            continue
        order_no = row.get("odno")
        branch_no = row.get("ord_gno_brno")
        if (
            not isinstance(order_no, str)
            or not order_no.isascii()
            or not order_no.isdecimal()
            or not order_no.strip("0")
            or not isinstance(branch_no, str)
            or not branch_no.isascii()
            or not branch_no.isdecimal()
        ):
            return None
        found.add(BrokerOrderIdentity(order_no=order_no, branch_no=branch_no))
    return found.pop() if len(found) == 1 else None


@dataclass(frozen=True, slots=True)
class OrderReadback:
    status: Literal["open", "filled", "cancelled", "rejected"]
    order_time: str
    fill_price: int | None = None


def read_confirmed_order(
    claim: OrderClaim, identity: BrokerOrderIdentity, rows: list[dict[str, object]]
) -> OrderReadback | None:
    """Require venue, order identity, and positive terminal evidence."""
    target = []
    for raw in rows:
        row = {key.lower(): value for key, value in raw.items()}
        if (
            row.get("odno") == identity.order_no
            and row.get("ord_gno_brno") == identity.branch_no
        ):
            target.append(row)
    if resolve_lost_ack(claim, target, complete=True) != identity:
        return None
    linked_cancel = any(
        row.get("orgn_odno") == identity.order_no
        and row.get("odno") != identity.order_no
        and row.get("ord_dt") == claim.sent_from.astimezone(KST).strftime("%Y%m%d")
        and row.get("pdno") == claim.symbol
        and row.get("ord_gno_brno") == identity.branch_no
        and row.get("excg_id_dvsn_cd") == "NXT"
        and row.get("rmn_qty") == "0"
        and row.get("sll_buy_dvsn_cd_name")
        == ("매수취소" if claim.side == "buy" else "매도취소")
        for raw in rows
        if (row := {key.lower(): value for key, value in raw.items()})
    )
    observed: set[OrderReadback] = set()
    for row in target:
        order_time = row.get("ord_tmd")
        if not isinstance(order_time, str):
            return None
        filled = row.get("tot_ccld_qty")
        remaining = row.get("rmn_qty")
        if filled == "1" and remaining == "0":
            price = row.get("avg_prvs")
            if (
                not isinstance(price, str)
                or not price.isascii()
                or not price.isdecimal()
            ):
                return None
            fill_price = int(price)
            if (
                fill_price <= 0
                or row.get("tot_ccld_amt") != str(fill_price)
                or (claim.side == "buy" and fill_price > claim.price)
                or (claim.side == "sell" and fill_price < claim.price)
            ):
                return None
            observed.add(OrderReadback("filled", order_time, fill_price))
        elif filled == "0" and (
            (remaining == "0" and row.get("cnc_cfrm_qty") == "1") or linked_cancel
        ):
            observed.add(OrderReadback("cancelled", order_time))
        elif filled == "0" and remaining == "0" and row.get("rjct_qty") == "1":
            observed.add(OrderReadback("rejected", order_time))
        elif filled == "0" and remaining == "1" and row.get("cncl_yn") == "N":
            observed.add(OrderReadback("open", order_time))
        else:
            return None
    if linked_cancel and any(item.status == "filled" for item in observed):
        return None
    return observed.pop() if len(observed) == 1 else None

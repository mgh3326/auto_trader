"""Read-only thesis performance and attribution from held snapshots and fills."""

from collections import Counter, deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.review import Trade
from app.models.strategy_sleeves import StrategySleeve
from app.models.trade_journal import TradeJournal
from app.services.level_plans import readers
from app.services.level_plans.rules import Bar
from app.services.level_plans.vocabulary import QUOTE_CURRENCY
from app.services.long_horizon_thesis import STRATEGY_ID, Thesis, latest_theses

KST = ZoneInfo("Asia/Seoul")
MARKET_INSTRUMENT = {
    "kr": "equity_kr",
    "kr_nxt": "equity_kr",
    "us": "equity_us",
    "us_day": "equity_us",
    "upbit": "crypto",
    "binance": "crypto",
}
HOLDINGS_MARKET = {"kr_nxt": "kr", "us_day": "us"}
BUCKETS = ("legacy", "strategy", "other")


_MOCK_QUANTITY = text("""
    SELECT held.value ->> 'quantity'
    FROM public.level_plans AS p
    JOIN public.level_plan_batches AS b ON b.id = p.batch_id
    CROSS JOIN LATERAL jsonb_array_elements(
        p.inputs #> '{held,quantity,accounts}'
    ) AS held(value)
    WHERE p.market = 'kr' AND p.symbol = :symbol
      AND p.account_type = 'mock' AND p.inputs ->> 'account' = 'kis_mock'
      AND p.inputs ->> 'mock_holdings_basis' = 'kis_mock_balance'
      AND held.value ->> 'account_ref' = :account_ref
      AND b.observed_at <= :cutoff
      AND CAST(b.params #>> '{mock_account,holdings_observed_at}' AS timestamptz)
          BETWEEN :earliest AND :cutoff
    ORDER BY b.observed_at DESC, p.id DESC
    LIMIT 1
""")


@dataclass(frozen=True)
class Fill:
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    strategy: bool
    filled_at: datetime | None = None

    @property
    def match_key(self) -> tuple[datetime | None, str, Decimal, Decimal, Decimal]:
        return self.filled_at, self.side, self.quantity, self.price, self.fee


def performance(
    opening: Decimal | None,
    ending: Decimal | None,
    start_close: Decimal | None,
    end_close: Decimal | None,
    fills: Sequence[Fill] | None,
    *,
    evidence_reason: str = "account_binding_unproven",
) -> dict:
    benchmark = (
        opening * (end_close - start_close)
        if opening is not None and start_close is not None and end_close is not None
        else None
    )
    base = {
        "legacy_quantity_at_thesis": opening,
        "ending_quantity": ending,
        "baseline_close": start_close,
        "ending_close": end_close,
        "buy_and_hold_change": benchmark,
        "strategy_bought_quantity": None,
        "realized_change": None,
        "unrealized_change": None,
        "change_vs_buy_and_hold": None,
        "attribution": None,
    }
    if fills is None:
        reason = evidence_reason
    elif opening is None or ending is None:
        reason = "holdings_unavailable"
    elif start_close is None or end_close is None:
        reason = "close_unavailable"
    else:
        measured = _fifo(opening, ending, start_close, end_close, fills)
        if measured is not None:
            realized = sum(item["realized_change"] for item in measured.values())
            unrealized = sum(item["unrealized_change"] for item in measured.values())
            return {
                **base,
                "status": "measured",
                "reason": None,
                "realized_change": realized,
                "unrealized_change": unrealized,
                "change_vs_buy_and_hold": realized + unrealized - benchmark,
                "strategy_bought_quantity": sum(
                    (f.quantity for f in fills if f.side == "buy" and f.strategy),
                    Decimal(0),
                ),
                "attribution": measured,
            }
        reason = "fills_do_not_reconcile"
    return {**base, "status": "unmeasured", "reason": reason}


def _fifo(
    opening: Decimal,
    ending: Decimal,
    start_close: Decimal,
    end_close: Decimal,
    fills: Sequence[Fill],
) -> dict | None:
    lots = deque([(opening, start_close, "legacy")] if opening else [])
    totals = {
        bucket: dict.fromkeys(
            ("ending_quantity", "realized_change", "unrealized_change"), Decimal(0)
        )
        for bucket in BUCKETS
    }
    for fill in fills:
        if fill.quantity <= 0 or fill.price <= 0 or fill.fee < 0:
            return None
        if fill.side == "buy":
            bucket = "strategy" if fill.strategy else "other"
            lots.append((fill.quantity, fill.price + fill.fee / fill.quantity, bucket))
            continue
        if fill.side != "sell":
            return None
        remaining = fill.quantity
        net_price = fill.price - fill.fee / fill.quantity
        while remaining > 0:
            if not lots:
                return None
            quantity, basis, bucket = lots.popleft()
            matched = min(quantity, remaining)
            totals[bucket]["realized_change"] += matched * (net_price - basis)
            remaining -= matched
            if quantity > matched:
                lots.appendleft((quantity - matched, basis, bucket))
    if sum(quantity for quantity, _, _ in lots) != ending:
        return None
    for quantity, basis, bucket in lots:
        totals[bucket]["ending_quantity"] += quantity
        totals[bucket]["unrealized_change"] += quantity * (end_close - basis)
    return totals


async def _quantity(db: AsyncSession, thesis: Thesis, at: datetime) -> Decimal | None:
    if thesis.market == "kr" and thesis.account_ref.startswith("acct_"):
        value = await db.scalar(
            _MOCK_QUANTITY,
            {
                "symbol": thesis.symbol,
                "account_ref": thesis.account_ref,
                "cutoff": at,
                "earliest": at - timedelta(days=3),
            },
        )
        return None if value is None else Decimal(value)
    accounts = await readers.held_accounts(
        db, HOLDINGS_MARKET.get(thesis.market, thesis.market), at
    )
    for account in accounts:
        if (
            account.ref == thesis.account_ref
            and account.complete
            and timedelta(0) <= at - account.observed_at <= timedelta(days=3)
        ):
            return account.quantities.get(thesis.symbol, Decimal(0))
    return None


def _mark(bars: tuple[Bar, ...], at: datetime) -> Decimal | None:
    if (
        bars
        and bars[-1].close > 0
        and timedelta(0) <= at - bars[-1].time <= timedelta(days=5)
    ):
        return bars[-1].close
    return None


async def _read_fills(
    db: AsyncSession, thesis: Thesis, cutoff: datetime
) -> tuple[tuple[Fill, ...] | None, str]:
    # KIS mock's HMAC reference is already used by the held level-plan producer.
    # Comparing only the broker prefix or account_mode would join different accounts.
    from app.services.kis_mock_level_plan_holdings import _account_ref

    mock_ref = _account_ref() if thesis.market == "kr" else None
    mock_bound = mock_ref is not None and mock_ref == thesis.account_ref
    account = "kis_mock" if mock_bound else thesis.account_ref
    instrument = MARKET_INSTRUMENT[thesis.market]
    journal_tag = exists().where(
        TradeJournal.trade_id == Trade.id,
        TradeJournal.strategy == STRATEGY_ID,
        TradeJournal.account == account,
        TradeJournal.side == Trade.side,
    )
    records = (
        await db.execute(
            select(Trade, journal_tag.label("strategy"))
            .where(
                Trade.account == account,
                Trade.symbol == thesis.symbol,
                Trade.instrument_type == instrument,
                Trade.currency == QUOTE_CURRENCY[thesis.market],
                Trade.trade_date > thesis.created_at,
                Trade.trade_date <= cutoff,
            )
            .order_by(Trade.trade_date, Trade.id)
        )
    ).all()
    if not mock_bound and not records:
        return None, "account_binding_unproven"
    fills = [
        Fill(
            trade.side,
            Decimal(str(trade.quantity)),
            Decimal(str(trade.price)),
            Decimal(str(trade.fee)),
            tagged,
            trade.trade_date,
        )
        for trade, tagged in records
    ]
    if not mock_bound:
        return tuple(fills), "account_binding_unproven"
    return (
        await _add_sleeve_attribution(db, thesis, cutoff, fills, instrument),
        "sleeve_fills_unreconciled",
    )


async def _add_sleeve_attribution(
    db: AsyncSession,
    thesis: Thesis,
    cutoff: datetime,
    fills: list[Fill],
    instrument: str,
) -> tuple[Fill, ...] | None:
    from app.services.strategy_sleeves.store import load_sleeve_inputs

    sleeves = (
        await db.scalars(
            select(StrategySleeve).where(
                StrategySleeve.rule_id == STRATEGY_ID,
                StrategySleeve.account_mode == "kis_mock",
                StrategySleeve.market == instrument,
            )
        )
    ).all()
    if not sleeves:
        return tuple(fills)
    # Aggregated or ambiguous trade records cannot safely attach a sleeve tag.
    matched = Counter()
    ledger_ids = set()
    for sleeve in sleeves:
        inputs = await load_sleeve_inputs(db, sleeve)
        if inputs.unattributed_rungs:
            return None
        for item in inputs.fills:
            if (
                item.ledger_id not in ledger_ids
                and item.symbol == thesis.symbol
                and thesis.created_at < item.filled_at <= cutoff
                and item.fifo_rank is None
            ):
                ledger_ids.add(item.ledger_id)
                matched[
                    (item.filled_at, item.side, item.quantity, item.price, item.fee)
                ] += 1
    available = Counter(fill.match_key for fill in fills)
    if any(available[key] != count for key, count in matched.items()):
        return None
    return tuple(
        Fill(
            fill.side,
            fill.quantity,
            fill.price,
            fill.fee,
            fill.strategy or fill.match_key in matched,
            fill.filled_at,
        )
        for fill in fills
    )


def _month_end(month: str) -> datetime:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=KST)
    if start.strftime("%Y-%m") != month:
        raise ValueError("invalid_month")
    following = start + timedelta(days=32)
    return following.replace(day=1) - timedelta(microseconds=1)


async def monthly_report(
    db: AsyncSession,
    month: str,
    now: datetime,
    *,
    market: str | None = None,
    account_refs: Collection[str] | None = None,
) -> dict:
    cutoff = _month_end(month)
    if cutoff > now:
        raise ValueError("month_not_complete")
    theses = await latest_theses(db, cutoff, market=market, account_refs=account_refs)
    rows = []
    for thesis in theses:
        opening = await _quantity(db, thesis, thesis.created_at)
        ending = await _quantity(db, thesis, cutoff)
        baseline = await readers.bars_for(
            db, thesis.market, [thesis.symbol], cutoff=thesis.created_at
        )
        end = await readers.bars_for(db, thesis.market, [thesis.symbol], cutoff=cutoff)
        start_close = _mark(baseline.get(thesis.symbol, ()), thesis.created_at)
        end_close = _mark(end.get(thesis.symbol, ()), cutoff)
        fills, evidence_reason = await _read_fills(db, thesis, cutoff)
        rows.append(
            {
                **thesis.model_dump(mode="json"),
                "currency": QUOTE_CURRENCY[thesis.market],
                "review_reason": thesis.review_reason(end_close, cutoff.date()),
                **performance(
                    opening,
                    ending,
                    start_close,
                    end_close,
                    fills,
                    evidence_reason=evidence_reason,
                ),
            }
        )
    return {"month": month, "cutoff": cutoff.isoformat(), "positions": rows}

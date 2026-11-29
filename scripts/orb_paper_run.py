"""Run one foreground ORB session on Alpaca Paper."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
    AlpacaPaperRequestError,
)
from app.services.orb_paper_order_ids import (
    ORB_ORDER_ID_PATTERN,
    ORB_SYMBOLS,
    OrbLeg,
    orb_client_order_id,
)
from research.orb_replay.fetch import (
    BARS_URL,
    FetchError,
    assert_allowed_url,
    load_credentials,
    parse_bar,
)
from research.orb_replay.rules import ET, Bar, opening_range_signal
from research.orb_replay.rvol import (
    BASELINE_SESSIONS,
    OPENING_LENGTH,
    OpeningRvol,
    OpeningVolume,
    opening_start,
    opening_volume,
)
from research.orb_replay.sessions import xnys_sessions

if TYPE_CHECKING:
    from app.services.brokers.alpaca.schemas import Order


def _proven_validation_rejection(exc: AlpacaPaperRequestError) -> bool:
    """Recognize explicit no-order validation responses, leaving duplicates ambiguous."""
    if exc.status_code not in {400, 403, 422}:
        return False
    prefix = f"HTTP {exc.status_code}: "
    if not str(exc).startswith(prefix):
        return False
    try:
        body = json.loads(str(exc)[len(prefix) :])
    except ValueError:
        return False
    if not isinstance(body, dict) or type(body.get("code")) is not int:
        return False
    message = body.get("message")
    if not isinstance(message, str):
        return False
    return (exc.status_code, body["code"], message) in {
        (400, 40010000, "request body format is invalid"),
        (422, 40010001, "notional must be > 0"),
        (422, 42210000, "requested asset is not fractionable"),
    } or (
        exc.status_code == 403
        and body["code"] == 40310000
        and message.startswith("insufficient qty available for order")
    )


SIGNAL_FEED = "iex"
BACKTEST_FEED = "sip"
FRESH_CLOCK = timedelta(seconds=5)
MINUTE = timedelta(minutes=1)
CANCEL_SETTLE_SECONDS = 10
TERMINAL_STATUSES = {"filled", "canceled", "expired", "rejected"}
RECONCILE_CHECK = "Run alpaca_paper_reconcile_orders for this client_order_id, then check retro/v1 manual_paper_orders."


class OrbRefusal(ValueError):
    """A curated CLI error safe to print."""


class Variant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    n: Literal[1, 2]
    rvol_threshold: Decimal = Field(gt=0, allow_inf_nan=False)
    symbols: tuple[str, ...]
    notional_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    sizing: Literal["notional", "whole_shares"]
    rule_engine_revision: str = Field(min_length=1)
    source_task: Literal[7262]
    source_artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    example_only: bool = False

    @field_validator("n", "source_task", mode="before")
    @classmethod
    def validate_integer(cls, value: object) -> int:
        if type(value) is not int:
            raise ValueError("must be an integer")
        return value

    @field_validator("symbols")
    @classmethod
    def validate_symbols(cls, symbols: tuple[str, ...]) -> tuple[str, ...]:
        if (
            not symbols
            or len(set(symbols)) != len(symbols)
            or set(symbols) - set(ORB_SYMBOLS)
        ):
            raise ValueError("symbols must be a unique subset of QQQ,NVDA")
        return symbols


RvolRule = Callable[[date, str, Sequence[Bar], Variant, OpeningRvol], Awaitable[bool]]
# Entries here must import the shared rule for the corresponding frozen revision.
SUPPORTED_RVOL_RULES: dict[str, RvolRule] = {}


def load_variant(path: Path, name: str) -> tuple[Variant, str]:
    data = path.read_bytes()
    variant = Variant.model_validate(json.loads(data, parse_float=Decimal))
    if variant.name != name:
        raise OrbRefusal("variant name must match the frozen file")
    return variant, sha256(data).hexdigest()


def now() -> datetime:
    return datetime.now(ET)


def session_window(day: date) -> tuple[datetime, datetime]:
    return opening_start(day), datetime.combine(day, time(10), ET)


class IexBars:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def opening_baseline(
        self, symbol: str, day: date
    ) -> tuple[OpeningVolume, ...]:
        prior = xnys_sessions(day - timedelta(days=45), day - timedelta(days=1))
        if len(prior) < BASELINE_SESSIONS:
            raise ValueError("insufficient IEX baseline sessions")

        async def sample(session: date) -> OpeningVolume:
            start = opening_start(session)
            bars = await self.closed(symbol, start, start + OPENING_LENGTH)
            return opening_volume(start, bars)

        # Gather errors as values so no historical GET is left running after a
        # failed baseline. A gap never substitutes a SIP or a shorter baseline.
        samples = await asyncio.gather(
            *(sample(session) for session in prior[-BASELINE_SESSIONS:]),
            return_exceptions=True,
        )
        return tuple(_verified_volume(sample) for sample in samples)

    async def closed(
        self, symbol: str, start: datetime, through: datetime
    ) -> list[Bar]:
        url = httpx.URL(BARS_URL)
        assert_allowed_url(url)
        response = await self.client.get(
            url,
            params={
                "symbols": symbol,
                "start": start.astimezone(UTC).isoformat(),
                "end": through.astimezone(UTC).isoformat(),
                "timeframe": "1Min",
                "feed": SIGNAL_FEED,
                "adjustment": "raw",
                "limit": 100,
            },
        )
        response.raise_for_status()
        payload = json.loads(response.content, parse_float=Decimal)
        if payload.get("next_page_token"):
            raise ValueError("incomplete IEX bar page")
        bars = payload.get("bars") or {}
        return [
            bar
            for item in bars.get(symbol, [])
            if start <= (bar := parse_bar(item)).start and bar.start + MINUTE <= through
        ]


def _verified_volume(sample: OpeningVolume | BaseException) -> OpeningVolume:
    if isinstance(sample, BaseException):
        raise sample
    return sample


def _leg_report(symbol_report: dict, day: date, symbol: str, leg: OrbLeg) -> dict:
    return symbol_report.setdefault(
        leg, {"client_order_id": orb_client_order_id(day, symbol, leg)}
    )


def _observe(report: dict, order, clock: Callable[[], datetime]) -> None:
    report.update(
        status=order.status,
        broker_order_id=order.id,
        broker_submitted_at=order.submitted_at,
        broker_filled_at=order.filled_at,
        broker_filled_qty=order.filled_qty,
        broker_filled_avg_price=order.filled_avg_price,
        journal_observed_at=clock(),
    )


def _pending(report: dict, status: str, next_check: str) -> None:
    report.update(status=status, next_check=next_check)


class PaperOrders:
    """Broker mutations for this CLI, guarded by the committed paper ledger."""

    def __init__(
        self, broker, sessions, *, enabled: str, confirm: bool, clock=now
    ) -> None:
        if enabled != "true" or confirm is not True:
            raise ValueError(
                "ORB paper mutations require exact env opt-in and confirmation"
            )
        self.broker = broker
        self.sessions = sessions
        self.clock = clock

    async def lookup(self, report: dict, *, symbol: str, side: str):
        cid = report["client_order_id"]
        try:
            order = await self.broker.get_order_by_client_order_id(cid)
            if order is None or (order.client_order_id, order.symbol, order.side) != (
                cid,
                symbol,
                side,
            ):
                raise ValueError("order identity unavailable")
            from app.services.alpaca_paper_ledger_service import (
                AlpacaPaperLedgerService,
            )

            async with self.sessions() as db:
                if not await AlpacaPaperLedgerService(db).bind_orb_submit(
                    cid,
                    broker_order_id=str(UUID(order.id)),
                    submitted_at=order.submitted_at,
                ):
                    raise ValueError("ledger order identity unavailable")
        except Exception as exc:
            _pending(
                report,
                "uncertain",
                f"GET by client_order_id ({type(exc).__name__}). {RECONCILE_CHECK}",
            )
            return None
        _observe(report, order, self.clock)
        report.pop("next_check", None)
        return order

    async def existing(self, report: dict) -> bool:
        from app.services.alpaca_paper_ledger_service import (
            ORB_NO_ORDER_REASONS,
            AlpacaPaperLedgerService,
        )

        async with self.sessions() as db:
            row = await AlpacaPaperLedgerService(db).get_by_client_order_id(
                report["client_order_id"]
            )
            if row is None:
                return False
            report["ledger_row_id"] = row.id
            if getattr(row, "error_summary", None) in ORB_NO_ORDER_REASONS:
                report["no_order_proven"] = True
                _pending(
                    report,
                    "rejected",
                    "Review the terminal no-order outcome before manual recovery.",
                )
            payload = getattr(row, "preview_payload", None) or {}
            for key in (
                "signal_bar_start",
                "signal_known_at",
                "opening_rvol",
                "variant_sha256",
            ):
                if key in payload:
                    report.setdefault(key, payload[key])
            return True

    async def submit(
        self,
        report: dict,
        *,
        symbol: str,
        leg: OrbLeg,
        start: datetime,
        deadline: datetime,
        qty: Decimal | None,
        notional: Decimal | None,
        metadata: dict,
        save: Callable[[], None],
        source_order: Order | None = None,
    ):
        from app.models.trading import InstrumentType
        from app.services.alpaca_paper_ledger_service import (
            AlpacaPaperLedgerService,
            OrbTerminalEntry,
        )
        from app.services.alpaca_paper_submit_service import sell_fill_is_reflected
        from app.services.brokers.alpaca.schemas import OrderRequest

        cid = report["client_order_id"]
        side = "buy" if leg == "entry" else "sell"
        if cid != orb_client_order_id(start.date(), symbol, leg):
            raise ValueError("unexpected ORB order identity")
        if await self.existing(report):
            if report.get("no_order_proven"):
                return None
            return await self.lookup(report, symbol=symbol, side=side)

        # The preview payload binds the exact intended economics and decision
        # evidence to the durable claim. This runner owns only its ORB IDs.
        claim_fields = {
            "client_order_id": cid,
            "execution_symbol": symbol,
            "execution_venue": "alpaca_paper",
            "execution_asset_class": "us_equity",
            "instrument_type": InstrumentType.equity_us,
            "order_type": "market",
            "time_in_force": "day",
            "preview_payload": metadata,
        }
        async with self.sessions() as db:
            ledger = AlpacaPaperLedgerService(db)
            position = None
            filled_sells = []
            source_id = orb_client_order_id(start.date(), symbol, "entry")
            if leg == "exit":
                if (
                    source_order is None
                    or qty is None
                    or source_order.filled_qty != qty
                    or (
                        source_order.client_order_id,
                        source_order.symbol,
                        source_order.side,
                    )
                    != (source_id, symbol, "buy")
                    or source_order.status not in TERMINAL_STATUSES
                ):
                    raise ValueError("ORB exit requires the exact terminal entry")
                await ledger.acquire_sell_reservation_lock(
                    account_mode="alpaca_paper", execution_symbol=symbol
                )
                competing = await ledger.list_open_sells(
                    account_mode="alpaca_paper",
                    execution_symbol=symbol,
                    for_update=True,
                )
                for row in competing:
                    if row.client_order_id == cid:
                        report["ledger_row_id"] = row.id
                        await db.rollback()
                        return await self.lookup(report, symbol=symbol, side=side)
                    try:
                        observed = await self.broker.get_order_by_client_order_id(
                            row.client_order_id
                        )
                    except AlpacaPaperRequestError:
                        continue  # the row remains locked and its hold remains counted
                    if (
                        observed is not None
                        and observed.status == "filled"
                        and observed.filled_avg_price is not None
                        and observed.filled_avg_price.is_finite()
                        and observed.filled_avg_price > 0
                        and (observed.client_order_id, observed.symbol, observed.side)
                        == (row.client_order_id, symbol, "sell")
                        and getattr(row, "broker_order_id", None) in (None, observed.id)
                        and (
                            not re.fullmatch(ORB_ORDER_ID_PATTERN, row.client_order_id)
                            or getattr(row, "broker_order_id", None) == observed.id
                        )
                    ):
                        filled_sells.append((row, observed.model_dump(mode="json")))
                position = await self.broker.get_position(symbol)
                if (
                    position is None
                    or position.symbol != symbol
                    or position.side != "long"
                    or position.qty_available is None
                    or not position.qty_available.is_finite()
                    or not position.qty.is_finite()
                    or any(
                        not sell_fill_is_reflected(
                            row,
                            observed,
                            position_qty=position.qty,
                            position_available=position.qty_available,
                        )
                        for row, observed in filled_sells
                    )
                ):
                    _pending(
                        report,
                        "position_unverified",
                        "Confirm the ORB fill and reflected sellable paper position.",
                    )
                    return None
            market = await self.broker.get_clock()
            checked_at = self.clock()
            if (
                not market.is_open
                or not start <= checked_at < deadline
                or abs(checked_at - market.timestamp) > FRESH_CLOCK
            ):
                _pending(
                    report,
                    "outside_send_window",
                    "Check the Alpaca regular-session clock and order status.",
                )
                return None
            if leg == "entry":
                claim = await ledger.claim_submit(
                    **claim_fields,
                    side=side,
                    requested_qty=qty,
                    requested_notional=notional,
                )
            else:
                assert (
                    position is not None
                    and source_order is not None
                    and qty is not None
                )
                for row, observed in filled_sells:
                    written = await ledger.record_status(
                        row.client_order_id,
                        observed,
                        commit=False,
                        return_write_result=True,
                        expected_broker_order_id=getattr(row, "broker_order_id", None),
                    )
                    if not written.applied:
                        _pending(
                            report,
                            "position_unverified",
                            "Reconcile the competing sell before recovering the ORB exit.",
                        )
                        return None
                claim = await ledger.reserve_sell_and_claim(
                    **claim_fields,
                    requested_qty=qty,
                    position_qty=position.qty,
                    position_available=position.qty_available,
                    source_client_order_id=source_id,
                    orb_terminal_entry=OrbTerminalEntry(
                        session=start.date(),
                        broker_order_id=source_order.id,
                        status=source_order.status,
                        filled_qty=qty,
                    ),
                )
            if claim.row is not None:
                report["ledger_row_id"] = claim.row.id
            if not claim.won:
                if claim.row is None:
                    _pending(
                        report,
                        "sell_reservation_refused",
                        "Check the paper position and open sell reservations.",
                    )
                    return None
                return await self.lookup(report, symbol=symbol, side=side)

            request = OrderRequest(
                symbol=symbol,
                side=side,
                type="market",
                time_in_force="day",
                qty=qty,
                notional=notional,
                client_order_id=cid,
            )
            report.update(status="sending", send_attempt_observed_at=self.clock())
            try:
                save()
            except OSError:
                report["no_order_proven"] = await ledger.reject_unbound_orb_submit(
                    cid, reason="orb_pre_send_report_failed"
                )
                raise
            sent_at = self.clock()
            if (
                not start <= sent_at < deadline
                or abs(sent_at - market.timestamp) > FRESH_CLOCK
            ):
                report["no_order_proven"] = await ledger.reject_unbound_orb_submit(
                    cid, reason="orb_send_window_elapsed"
                )
                _pending(
                    report,
                    "outside_send_window",
                    "Check the claim; the runner recorded a pre-send rejection.",
                )
                return None
            report["order_sent_at"] = sent_at
            try:
                order = await self.broker.submit_order(request)
                if (order.client_order_id, order.symbol, order.side) != (
                    cid,
                    symbol,
                    side,
                ):
                    raise ValueError("broker order echo mismatch")
                _observe(report, order, self.clock)
                if not await ledger.bind_orb_submit(
                    cid,
                    broker_order_id=str(UUID(order.id)),
                    submitted_at=order.submitted_at,
                ):
                    raise ValueError("ledger order identity unavailable")
                return order
            except Exception as exc:
                if (
                    isinstance(exc, AlpacaPaperRequestError)
                    and _proven_validation_rejection(exc)
                    and await ledger.reject_unbound_orb_submit(
                        cid, reason="orb_broker_validation_rejected"
                    )
                ):
                    report["no_order_proven"] = True
                    _pending(
                        report,
                        "rejected",
                        "Review the proven broker validation rejection before manual recovery.",
                    )
                    return None
                _pending(
                    report,
                    "uncertain",
                    f"GET by client_order_id ({type(exc).__name__}). {RECONCILE_CHECK}",
                )
                save()
        return await self.lookup(report, symbol=symbol, side=side)

    async def cancel(self, report: dict, order) -> None:
        # Only a positively bound, still-open entry can reach this method.
        from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService

        try:
            await self.broker.cancel_order(str(UUID(order.id)))
            report["cancel_acknowledged_at"] = self.clock()
            async with self.sessions() as db:
                await AlpacaPaperLedgerService(db).record_cancel(
                    report["client_order_id"],
                    cancel_status="requested",
                )
        except Exception as exc:
            report["cancel_error"] = type(exc).__name__

    async def reconcile(self, report: dict) -> None:
        from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService
        from app.services.alpaca_paper_reconcile_service import (
            AlpacaPaperReconcileService,
        )

        cid = report["client_order_id"]
        try:
            async with self.sessions() as db:
                ledger = AlpacaPaperLedgerService(db)
                result = await AlpacaPaperReconcileService(
                    ledger, self.broker
                ).reconcile(
                    client_order_id=cid,
                    dry_run=False,
                )
                row = await ledger.get_by_client_order_id(cid)
                report["reconcile_observed_at"] = self.clock()
                if row is not None:
                    report["ledger_row_id"] = row.id
                    report["ledger_state"] = row.lifecycle_state
                # Reconcile reasons can contain raw upstream exceptions.
                report["reconcile_actions"] = [
                    item["action"] for item in result["reconciled"]
                ]
                if (
                    row is not None
                    and report.get("broker_filled_qty") is not None
                    and row.filled_qty == report["broker_filled_qty"]
                    and row.lifecycle_state
                    in {
                        "filled",
                        "canceled",
                        "final_reconciled",
                        "position_reconciled",
                        "anomaly",
                    }
                    and not any(
                        item.get("requires_manual_review")
                        for item in result["reconciled"]
                    )
                ):
                    report.pop("reconcile_error", None)
                    report.pop("reconcile_status", None)
                    return
        except Exception as exc:
            report["reconcile_error"] = type(exc).__name__
        report["reconcile_status"] = "reconcile_lag"
        report.setdefault("next_check", RECONCILE_CHECK)


async def _wait_until(target: datetime, clock, sleep) -> None:
    while (remaining := (target - clock()).total_seconds()) > 0:
        await sleep(remaining)


async def run_symbol(
    day: date,
    symbol: str,
    variant: Variant,
    rvol_rule: RvolRule,
    bars: IexBars,
    orders: PaperOrders | None,
    report: dict,
    metadata: dict,
    save: Callable[[], None],
    *,
    clock=now,
    sleep=asyncio.sleep,
) -> None:
    from app.services.alpaca_paper_ledger_service import KNOWN_OPEN_BROKER_STATUSES

    start, exit_at = session_window(day)
    entry = _leg_report(report, day, symbol, "entry")
    exit_leg = _leg_report(report, day, symbol, "exit")
    exit_leg["due_at"] = exit_at
    existing = orders is not None and await orders.existing(entry)
    if existing and entry.get(
        "variant_sha256", metadata.get("variant_sha256")
    ) != metadata.get("variant_sha256"):
        report["next_check"] = (
            "Use the frozen variant already bound to the existing paper entry."
        )
        return

    if not existing:
        if clock() >= exit_at:
            report["signal_status"] = "signal_window_not_evaluated"
            report["next_check"] = (
                "Review the IEX signal window in the separate replay."
            )
            return
        try:
            baseline = await bars.opening_baseline(symbol, day)
        except (FetchError, httpx.HTTPError, ValueError) as exc:
            baseline = ()
            report["rvol_error"] = type(exc).__name__
            report["next_check"] = (
                "Check IEX data for all 14 prior XNYS opening windows."
            )
        await _wait_until(start + 6 * MINUTE, clock, sleep)
        report["signal_status"] = "signal_window_not_evaluated"
        rvol = None
        while clock() < exit_at:
            try:
                received = await bars.closed(symbol, start, clock())
            except (FetchError, httpx.HTTPError, ValueError) as exc:
                report["signal_status"] = "data_unavailable"
                report["signal_error"] = type(exc).__name__
                await sleep(1)
                continue
            known_at = clock()
            closed_through = min(
                known_at.replace(second=0, microsecond=0) - MINUTE, exit_at - 2 * MINUTE
            )
            required = {
                start + offset * MINUTE
                for offset in range(max(0, (closed_through - start) // MINUTE + 1))
            }
            present = {bar.start for bar in received if bar.start in required}
            if present != required or sum(
                bar.start in required for bar in received
            ) != len(required):
                report["signal_status"] = "missing_or_duplicate_iex_bars"
                await sleep(1)
                continue
            if baseline:
                try:
                    rvol = OpeningRvol(
                        SIGNAL_FEED, opening_volume(start, received), baseline
                    )
                except ValueError as exc:
                    rvol = None
                    report.pop("opening_rvol", None)
                    report["rvol_error"] = type(exc).__name__
                    report["next_check"] = (
                        "Check the current and prior IEX opening volumes."
                    )
                else:
                    report["opening_rvol"] = rvol.as_record()
                    report.pop("rvol_error", None)
                    report.pop("next_check", None)
            signal = opening_range_signal(day, received, variant.n)
            if signal is not None:
                entry_start = signal.start + MINUTE
                deadline = min(entry_start + MINUTE, exit_at)
                signal_record = {
                    "signal_bar_start": signal.start,
                    "signal_known_at": known_at,
                }
                report.update(signal_record)
                entry.update(signal_record, due_at=entry_start)
                exit_leg.update(signal_record)
                if not entry_start <= known_at < deadline:
                    report["signal_status"] = "signal_received_too_late"
                elif rvol is None:
                    report["signal_status"] = "rvol_unavailable"
                elif not await rvol_rule(day, symbol, received, variant, rvol):
                    report["signal_status"] = "rvol_below_threshold"
                elif orders is None:
                    report["signal_status"] = "dry_run_signal"
                else:
                    report["signal_status"] = "qualified"
                    qty = (
                        variant.notional_usd // signal.close
                        if variant.sizing == "whole_shares"
                        else None
                    )
                    if qty is not None and qty <= 0:
                        _pending(
                            entry,
                            "quantity_below_one_share",
                            "Check the variant sizing and signal price.",
                        )
                    else:
                        await orders.submit(
                            entry,
                            symbol=symbol,
                            leg="entry",
                            start=entry_start,
                            deadline=deadline,
                            qty=qty,
                            notional=variant.notional_usd if qty is None else None,
                            metadata={
                                **metadata,
                                "signal_bar_start": signal.start.isoformat(),
                                "signal_known_at": known_at.isoformat(),
                                "opening_rvol": rvol.as_record(),
                            },
                            save=save,
                        )
                save()
                break
            if closed_through == exit_at - 2 * MINUTE:
                report["signal_status"] = "no_signal"
                break
            await sleep(1)

    if report.get("signal_status") in {
        "data_unavailable",
        "missing_or_duplicate_iex_bars",
        "signal_received_too_late",
        "signal_window_not_evaluated",
    }:
        report["next_check"] = (
            "Review closed IEX bars and their availability in the signal window."
        )
    if orders is None or "ledger_row_id" not in entry or entry.get("no_order_proven"):
        return

    for key in ("signal_bar_start", "signal_known_at"):
        if key in entry:
            exit_leg.setdefault(key, entry[key])
    await _wait_until(exit_at, clock, sleep)
    initial_read_by = min(
        clock() + timedelta(seconds=CANCEL_SETTLE_SECONDS), exit_at + MINUTE
    )
    order = None
    while clock() < initial_read_by:
        order = await orders.lookup(entry, symbol=symbol, side="buy")
        if order is not None:
            break
        await sleep(1)
    if order is not None and order.status in KNOWN_OPEN_BROKER_STATUSES:
        if (
            clock() < exit_at + MINUTE
            and order.status != "pending_cancel"
            and not entry.get("cancel_acknowledged_at")
        ):
            entry["cancel_attempted_at"] = clock()
            save()
            await orders.cancel(entry, order)
            save()
        settle_by = min(
            clock() + timedelta(seconds=CANCEL_SETTLE_SECONDS), exit_at + MINUTE
        )
        while clock() < settle_by:
            order = await orders.lookup(entry, symbol=symbol, side="buy")
            if order is not None and order.status in TERMINAL_STATUSES:
                break
            await sleep(1)

    if order is None or order.status not in TERMINAL_STATUSES:
        _pending(
            entry,
            "uncertain",
            "Check the entry and cancellation by client_order_id before any sell.",
        )
    elif order.filled_qty == 0 and order.status != "filled":
        _pending(
            entry, "not_filled", "Confirm the terminal zero fill in the paper ledger."
        )
    elif (
        order.filled_qty is not None
        and order.filled_qty.is_finite()
        and order.filled_qty > 0
        and order.filled_avg_price is not None
        and order.filled_avg_price.is_finite()
        and order.filled_avg_price > 0
    ):
        if order.filled_at is None:
            entry["next_check"] = (
                "Check the broker FILL activity for the entry fill timestamp."
            )
        elif order.filled_at > exit_at:
            entry["next_check"] = (
                "Verify the entry filled after the scheduled exit boundary."
            )
            report["entry_filled_after_exit_due"] = True
        await orders.submit(
            exit_leg,
            symbol=symbol,
            leg="exit",
            start=exit_at,
            deadline=exit_at + MINUTE,
            qty=order.filled_qty,
            notional=None,
            metadata={
                **metadata,
                "signal_bar_start": _encode(entry.get("signal_bar_start")),
                "signal_known_at": _encode(entry.get("signal_known_at")),
                "opening_rvol": report.get("opening_rvol") or entry.get("opening_rvol"),
            },
            save=save,
            source_order=order,
        )
    else:
        _pending(
            entry,
            "uncertain",
            "Check broker entry fill quantity and average price.",
        )

    save()
    if "ledger_row_id" in exit_leg and not exit_leg.get("no_order_proven"):
        while clock() < exit_at + MINUTE:
            exit_order = await orders.lookup(exit_leg, symbol=symbol, side="sell")
            if exit_order is not None and exit_order.status in TERMINAL_STATUSES:
                break
            await sleep(1)
        if exit_leg.get("status") != "filled":
            exit_leg.setdefault(
                "next_check",
                "Check the exit and remaining paper position by client_order_id.",
            )
        elif exit_leg.get("broker_filled_at") is None:
            exit_leg["next_check"] = (
                "Check the broker FILL activity for the exit fill timestamp."
            )
        await orders.reconcile(exit_leg)
    await orders.reconcile(entry)
    _record_paper_pnl(report, entry, exit_leg)


def _record_paper_pnl(report: dict, entry: dict, exit_leg: dict) -> None:
    report["gross_paper_pnl_usd"] = None
    report["pnl_status"] = "matched_broker_fills_unavailable"
    if (
        entry.get("status") not in TERMINAL_STATUSES
        or exit_leg.get("status") != "filled"
    ):
        return
    values = [
        leg.get(key)
        for leg in (entry, exit_leg)
        for key in ("broker_filled_qty", "broker_filled_avg_price")
    ]
    if any(value is None for value in values):
        return
    buy_qty, buy_price, sell_qty, sell_price = map(Decimal, map(str, values))
    if (
        all(
            value.is_finite() and value > 0
            for value in (buy_qty, buy_price, sell_qty, sell_price)
        )
        and buy_qty == sell_qty
    ):
        report["gross_paper_pnl_usd"] = str(sell_qty * (sell_price - buy_price))
        report["pnl_status"] = "matched_alpaca_paper_fills"
    else:
        report["next_check"] = (
            "Compare the entry and exit fill quantities and prices in Alpaca Paper."
        )


def _encode(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _paper_broker():
    from app.services.brokers.alpaca.config import AlpacaPaperSettings
    from app.services.brokers.alpaca.service import AlpacaPaperBrokerService

    config = AlpacaPaperSettings.from_app_settings()
    if not all(
        value and value.strip()
        for value in (
            config.expected_account_id_suffix,
            config.expected_account_number_suffix,
        )
    ):
        raise OrbRefusal("both expected paper account suffixes are required")
    return AlpacaPaperBrokerService(settings=config)


async def _run(
    args: argparse.Namespace, variant: Variant, digest: str, *, enabled: str
) -> int:
    import fcntl
    from tempfile import NamedTemporaryFile

    day = now().date()
    dry_run = args.dry_run or not args.confirm
    metadata = {
        "signal_feed": SIGNAL_FEED,
        "backtest_feed": BACKTEST_FEED,
        "variant": variant.name,
        "variant_sha256": digest,
        "source_artifact_sha256": variant.source_artifact_sha256,
        "rule_engine_revision": variant.rule_engine_revision,
    }
    report = {
        **metadata,
        "session_date": day.isoformat(),
        "shadow_session_date": day.isoformat(),
        "dry_run": dry_run,
        "feeds": {
            "iex": {
                "basis": "iex_signal_and_alpaca_paper_broker_fills",
                "symbols": {
                    symbol: {"gross_paper_pnl_usd": None} for symbol in variant.symbols
                },
            },
            "sip": {
                "basis": "historical_backtest_source_only",
                "source_artifact_sha256": variant.source_artifact_sha256,
                "session_signals": None,
                "session_pnl_usd": None,
                "reason": "paper_session_outside_2016_2024_backtest",
            },
        },
        "session_status": "running",
    }
    print(
        json.dumps({**metadata, "dry_run": dry_run, "session_date": day.isoformat()}),
        flush=True,
    )
    rule = SUPPORTED_RVOL_RULES.get(variant.rule_engine_revision)
    if variant.example_only or variant.source_artifact_sha256 == "0" * 64:
        raise OrbRefusal("test-only variants cannot run in the CLI")
    if enabled != "true":
        if dry_run:
            return 0
        raise OrbRefusal('ORB_PAPER_RUNNER_ENABLED must be exactly "true"')
    if rule is None:
        raise OrbRefusal(
            "the selected hk 7262 shared RVOL rule revision is unavailable"
        )
    if not xnys_sessions(day, day):
        raise OrbRefusal("today is not an XNYS session")
    _, exit_at = session_window(day)
    if now() >= exit_at + MINUTE:
        raise OrbRefusal("today's ORB foreground window has ended")

    directory = Path.home() / "work/at-research/orb-paper"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"{day.isoformat()}{'.dry-run' if dry_run else ''}.json"
    lock = target.with_suffix(".lock")
    key, secret = load_credentials()
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if target.exists():
            prior = json.loads(target.read_bytes(), parse_float=Decimal)
            if prior["variant_sha256"] != digest:
                raise OrbRefusal(
                    "today's report already binds a different frozen variant"
                )
            report["feeds"][SIGNAL_FEED] = prior["feeds"][SIGNAL_FEED]

        def save() -> None:
            with NamedTemporaryFile(dir=directory, mode="w", delete=False) as output:
                temp = Path(output.name)
                try:
                    json.dump(report, output, default=_encode, indent=2)
                    output.flush()
                    temp.replace(target)
                finally:
                    temp.unlink(missing_ok=True)

        save()
        orders = None
        try:
            if not dry_run:
                from app.core.db import AsyncSessionLocal

                broker = _paper_broker()
                account = await broker.get_account()
                if (
                    account.status != "ACTIVE"
                    or account.account_blocked
                    or account.trading_blocked
                ):
                    raise OrbRefusal("paper account is inactive or blocked")
                orders = PaperOrders(
                    broker, AsyncSessionLocal, enabled=enabled, confirm=args.confirm
                )
        except Exception as exc:
            report.update(
                session_status="preflight_failed",
                preflight_error=type(exc).__name__,
                next_check="Check paper endpoint, account status and configured identity suffixes before retrying.",
            )
            save()
            raise

        async with httpx.AsyncClient(
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=2.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:

            async def run_one(symbol: str) -> bool:
                state = report["feeds"][SIGNAL_FEED]["symbols"][symbol]
                try:
                    await run_symbol(
                        day,
                        symbol,
                        variant,
                        rule,
                        IexBars(client),
                        orders,
                        state,
                        metadata,
                        save,
                    )
                except Exception as exc:
                    state.update(
                        error=type(exc).__name__,
                        next_check="Inspect the report and paper ledger for both deterministic IDs before recovery.",
                    )
                    return False
                finally:
                    save()
                return True

            try:
                results = await asyncio.gather(
                    *(run_one(symbol) for symbol in variant.symbols)
                )
                unresolved = any(
                    state.get("next_check")
                    or any(
                        state.get(leg, {}).get("next_check")
                        for leg in ("entry", "exit")
                    )
                    for state in report["feeds"][SIGNAL_FEED]["symbols"].values()
                )
                report["session_status"] = (
                    "needs_review" if unresolved or not all(results) else "finished"
                )
            finally:
                if report["session_status"] == "running":
                    report["session_status"] = "interrupted"
                    report["next_check"] = (
                        "Check both deterministic order IDs and any open paper position."
                    )
                save()
    print(target, flush=True)
    return int(report["session_status"] != "finished")


def main() -> int:
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", required=True)
    parser.add_argument("--notional-usd", required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--variant-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    try:
        enabled = os.environ.get("ORB_PAPER_RUNNER_ENABLED", "false")
        if args.confirm and not args.dry_run and enabled != "true":
            raise OrbRefusal('ORB_PAPER_RUNNER_ENABLED must be exactly "true"')
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", args.variant):
            raise OrbRefusal("invalid variant name")
        path = (
            args.variant_file
            or Path.home()
            / "work/at-research/orb-paper/variants"
            / f"{args.variant}.json"
        )
        variant, digest = load_variant(path, args.variant)
        if (
            tuple(args.symbols.split(",")) != variant.symbols
            or Decimal(args.notional_usd) != variant.notional_usd
        ):
            raise OrbRefusal("CLI symbols and notional must match the frozen variant")
        return asyncio.run(_run(args, variant, digest, enabled=enabled))
    except OrbRefusal as exc:
        parser.exit(2, f"ORB paper refused. {exc}\n")
    except (
        ValueError,
        InvalidOperation,
        OSError,
        RuntimeError,
        AlpacaPaperConfigurationError,
        AlpacaPaperEndpointError,
        AlpacaPaperRequestError,
    ) as exc:
        # Upstream and model errors can echo raw payloads. Only show curated
        # CLI messages at validation sites and safe diagnostics here.
        parser.exit(
            2,
            f"ORB paper refused or stopped ({type(exc).__name__}). Check gate, frozen variant, session and paper settings.\n",
        )
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

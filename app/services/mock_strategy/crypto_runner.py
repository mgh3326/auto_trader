"""Manual ROB-1474 crypto episodes with durable one-send claims."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.monitoring.execution_metrics import execution_stage, record_execution_stage
from app.services.alpaca_paper_crypto_fee_evidence import (
    BASE_FEE_SLACK,
    RETIRED_FEE_REASONS,
    FeeLeg,
    booked_fee_is_consistent,
    exact_decimal,
    match_crypto_fee,
    round_trip_net_pnl,
)
from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.mock_strategy.crypto_brokers import (
    CryptoBroker,
    FillEvidence,
    PreDispatchRefusal,
    require_enabled,
)
from app.services.mock_strategy.crypto_orders import (
    BelowVenueMinimum,
    client_id,
    positive,
    strategy_id,
)
from app.services.mock_strategy.crypto_signals import BASELINE, HORIZONS
from app.services.mock_strategy.recorder import (
    OrderIntent,
    merge_fee_evidence,
    merge_net_pnl,
)
from research.stock_selection.dataset import decision_at


def _entry_status(evidence: FillEvidence) -> str:
    if evidence.terminal:
        if evidence.filled_qty:
            return "filled"
        return "rejected" if evidence.status == "REJECTED" else "canceled"
    return "partially_filled" if evidence.filled_qty else "accepted"


async def _save(recorder: Any, order: Any, evidence: FillEvidence) -> None:
    await recorder.update(
        order.client_order_id,
        status=_entry_status(evidence),
        broker_order_id=evidence.broker_order_id,
        entry_price=evidence.price,
        opened_at=(
            datetime.now(UTC)
            if evidence.filled_qty and getattr(order, "opened_at", None) is None
            else None
        ),
        meta={
            "filled_qty": str(evidence.filled_qty),
            "entry_terminal": evidence.terminal,
            "broker_status": evidence.status,
        },
    )


async def _send(
    recorder: Any, broker: CryptoBroker, order: Any, *, confirm: bool
) -> dict:
    venue = "binance"
    record_execution_stage(
        venue=venue,
        market="crypto",
        account_kind="mock",
        stage="receive",
        outcome="success",
        duration_seconds=0.0,
    )
    detection_started_at = time.perf_counter()
    detected = order.status == "planned"
    record_execution_stage(
        venue=venue,
        market="crypto",
        account_kind="mock",
        stage="detect",
        outcome="success" if detected else "blocked",
        duration_seconds=time.perf_counter() - detection_started_at,
    )
    require_enabled(order.venue, confirm=confirm)
    if order.status != "planned":
        return {
            "client_order_id": order.client_order_id,
            "status": "replayed",
            "submitted": False,
        }
    gate_started_at = time.perf_counter()
    try:
        await broker.preflight(order, confirm=confirm)
    except PreDispatchRefusal as exc:
        record_execution_stage(
            venue=venue,
            market="crypto",
            account_kind="mock",
            stage="gate",
            outcome="blocked",
            duration_seconds=time.perf_counter() - gate_started_at,
        )
        return {
            "client_order_id": order.client_order_id,
            "status": "preflight_refused",
            "submitted": False,
            "reason_class": exc.reason_class,
        }
    if not await recorder.claim(order.client_order_id):
        record_execution_stage(
            venue=venue,
            market="crypto",
            account_kind="mock",
            stage="gate",
            outcome="blocked",
            duration_seconds=time.perf_counter() - gate_started_at,
        )
        return {
            "client_order_id": order.client_order_id,
            "status": "replayed",
            "submitted": False,
        }
    try:
        record_execution_stage(
            venue=venue,
            market="crypto",
            account_kind="mock",
            stage="gate",
            outcome="success",
            duration_seconds=time.perf_counter() - gate_started_at,
        )
        with execution_stage(
            venue=venue,
            market="crypto",
            account_kind="mock",
            stage="broker_accept",
        ) as broker_observation:
            evidence = await broker.submit(order, confirm=confirm)
            if not evidence.broker_order_id:
                broker_observation.mark("uncertain")
        with execution_stage(
            venue=venue,
            market="crypto",
            account_kind="mock",
            stage="fill_reconcile",
        ) as fill_observation:
            await _save(recorder, order, evidence)
            if not evidence.terminal:
                fill_observation.mark("uncertain")
    except PreDispatchRefusal as exc:
        # Only the broker adapter's checks, before its POST, can grant this proof.
        await recorder.update(
            order.client_order_id,
            status="rejected",
            meta={"no_order_sent": True, "pre_dispatch_reason_class": exc.reason_class},
        )
        return {
            "client_order_id": order.client_order_id,
            "status": "rejected",
            "submitted": False,
            "reason_class": exc.reason_class,
        }
    except httpx.HTTPStatusError as exc:
        try:
            await recorder.update(order.client_order_id, status="uncertain")
        except Exception:
            raise exc

        def _continue_after_http_status(status_code: int | None) -> bool:
            return (
                status_code is not None
                and 400 <= status_code < 500
                and status_code not in {401, 403, 418, 429}
            )

        status_code = getattr(exc.response, "status_code", None)
        if order.side not in {"buy", "short"} or not _continue_after_http_status(
            status_code
        ):
            raise
        return {
            "client_order_id": order.client_order_id,
            "status": "uncertain",
            "submitted": None,
            "error_class": "HTTPStatusError",
        }
    except BaseException:
        # A committed sending fence survives even if this status update fails.
        # No exception, timeout or missing lookup grants permission to resend.
        try:
            await recorder.update(order.client_order_id, status="uncertain")
        except Exception:
            pass  # Preserve the dispatch/control exception; sending stays durable.
        raise
    return {
        "client_order_id": order.client_order_id,
        "status": _entry_status(evidence),
        "submitted": True,
    }


async def _confirmed_absent(
    recorder: Any,
    broker: Any,
    row: Any,
    *,
    window_start: datetime | None,
    all_rows: list,
    dry_run: bool,
) -> bool:
    """Binance spot demo -2013 closure: lookup absent AND no own trade in myTrades.

    Only a never-bound sending/uncertain leg qualifies; the caller re-raises the
    original not-found error when this returns False, so state is unchanged.
    """
    if (
        row.venue != "binance_spot_demo"
        or row.status not in {"sending", "uncertain"}
        or row.broker_order_id is not None
        or window_start is None
    ):
        return False
    others = frozenset(
        str(r.broker_order_id)
        for r in all_rows
        if r.broker_order_id is not None
        and r.client_order_id != row.client_order_id
        and r.symbol == row.symbol  # Binance order IDs are per-symbol sequences
    )
    if not await broker.confirm_absence(
        row, window_start=window_start, other_order_ids=others
    ):
        return False
    if not dry_run:
        closed = await recorder.confirm_binance_spot_absence(
            row.client_order_id, account_ref=row.account_ref
        )
        if closed.status != "rejected":
            return False
    return True


def _output(order: OrderIntent) -> dict:
    return {
        "client_order_id": order.client_order_id,
        "symbol": order.symbol,
        "side": order.side,
        "qty": str(order.qty),
        "notional": str(order.notional),
        "strategy_id": order.strategy_id,
        "venue": order.venue,
        "exit_due_at": order.exit_due_at.isoformat() if order.exit_due_at else None,
    }


async def run_lists(
    payload: dict,
    *,
    venue: str,
    asof: date,
    broker: CryptoBroker,
    recorder: Any = None,
    horizon: int = 3,
    notional: Decimal = Decimal("1000"),
    dry_run: bool = True,
    confirm: bool = False,
    now: datetime | None = None,
) -> dict:
    if (
        horizon not in HORIZONS
        or payload.get("model") != BASELINE
        or payload.get("panel_venue") != "binance_usdt_spot"
        or payload.get("asof") != asof.isoformat()
    ):
        raise ValueError("frozen Binance signal contract mismatch")
    positive(notional)
    decision = decision_at("crypto", asof).to_pydatetime()
    now = now or datetime.now(UTC)
    if not dry_run:
        require_enabled(venue, confirm=confirm)
        if not decision <= now < decision + timedelta(days=1):
            raise ValueError("only the latest completed UTC candle may open orders")
    direction = "down" if venue == "binance_futures_demo" else "up"
    names = payload["horizons"][str(horizon)][direction]
    if len(names) != 10 or len({n["symbol"] for n in names}) != 10:
        raise ValueError("exactly ten distinct signals required")
    sid = strategy_id(horizon)
    symbols = [n["symbol"] for n in names]
    batch = (
        []
        if dry_run
        else [
            row
            for row in await recorder.list_orders(
                venue=venue, account_ref=broker.account_ref
            )
            if row.strategy_id == sid
            and row.side in {"buy", "short"}
            and row.meta.get("asof") == asof.isoformat()
        ]
    )
    if batch and any(
        row.meta.get("signal_symbols") != symbols
        or row.meta.get("input_prefix_sha256") != payload["input_prefix_sha256"]
        or row.meta.get("target_notional") != str(notional)
        for row in batch
    ):
        raise ValueError("dated strategy batch conflict")
    plans, skipped, existing = [], [], []
    for name in names:
        symbol = name["symbol"]
        if (
            not isinstance(symbol, str)
            or not symbol.isascii()
            or not symbol.isalnum()
            or not symbol.endswith("USDT")
        ):
            raise ValueError("invalid Binance USDT symbol")
        cid = client_id(sid, venue, broker.account_ref, asof.isoformat(), symbol)
        if batch and symbol not in batch[0].meta["planned_symbols"]:
            skipped.append(
                {"symbol": symbol, "reason": "original_batch_venue_excluded"}
            )
            continue
        if not dry_run:
            prior = await recorder.get(cid)
            if prior is not None:
                if prior.meta.get("input_prefix_sha256") != payload[
                    "input_prefix_sha256"
                ] or prior.meta.get("target_notional") != str(notional):
                    raise ValueError("dated strategy intent conflict")
                existing.append(prior)
                continue
        try:
            rules = await (
                broker.entry_rules(symbol)
                if venue == "binance_futures_demo"
                else broker.rules(symbol)
            )
            price = await broker.price(symbol)
            qty = rules.floor(notional / price, price)
        except (ValueError, StopAsyncIteration, StopIteration):
            skipped.append(
                {"symbol": symbol, "reason": "venue_sizing_or_listing_unavailable"}
            )
            continue
        plans.append(
            OrderIntent(
                strategy_id=sid,
                venue=venue,
                account_ref=broker.account_ref,
                episode_id=cid,
                symbol=symbol,
                side="short" if direction == "down" else "buy",
                qty=qty,
                notional=qty * price,
                client_order_id=cid,
                exit_due_at=decision + timedelta(days=horizon),
                meta={
                    "asof": asof.isoformat(),
                    "baseline": BASELINE,
                    "horizon": horizon,
                    "version": "v1",
                    "panel_venue": "binance_usdt_spot",
                    "target_notional": str(notional),
                    "input_prefix_sha256": payload["input_prefix_sha256"],
                },
            )
        )
    if dry_run:
        would_set = []
        eligible = []
        if venue == "binance_futures_demo":
            for plan in plans:
                try:
                    change = await broker.inspect_entry_settings(plan.symbol)
                    if change is not None:
                        would_set.append(change)
                    eligible.append(plan)
                except PreDispatchRefusal as exc:
                    skipped.append({"symbol": plan.symbol, "reason": exc.reason_class})
                except Exception:
                    skipped.append(
                        {
                            "symbol": plan.symbol,
                            "reason": "settings_evidence_unavailable",
                        }
                    )
        return {
            "dry_run": True,
            "orders": [
                _output(p)
                for p in (eligible if venue == "binance_futures_demo" else plans)
            ],
            "skipped": skipped,
            "would_set": would_set,
        }
    planned_symbols = [p.symbol for p in plans] + [r.symbol for r in existing]
    plans = [
        replace(
            p,
            meta={
                **p.meta,
                "signal_symbols": symbols,
                "planned_symbols": planned_symbols,
            },
        )
        for p in plans
    ]
    # Existing immutable intent mismatches reject the whole batch before POST.
    rows = existing + await recorder.record_many(plans)
    outcomes, settings_changes, settings_events = [], [], []
    for row in rows:
        if venue == "binance_futures_demo" and row.status == "planned":

            async def audit(event: dict, cid: str = row.client_order_id) -> None:
                settings_events.append(event)
                await recorder.record_settings_event(cid, event)

            try:
                change = await broker.prepare_entry_settings(
                    row.symbol, confirm=confirm, audit=audit
                )
                if change is not None:
                    settings_changes.append(change)
            except PreDispatchRefusal as exc:
                outcomes.append(
                    {
                        "client_order_id": row.client_order_id,
                        "status": "preflight_refused",
                        "submitted": False,
                        "reason_class": exc.reason_class,
                    }
                )
                continue
        outcomes.append(await _send(recorder, broker, row, confirm=confirm))
    return {
        "dry_run": False,
        "orders": outcomes,
        "skipped": skipped,
        "settings_changes": settings_changes,
        "settings_events": settings_events,
    }


async def _booked_entry_net_for_exit(
    entry: Any,
    evidence: FillEvidence,
    *,
    broker: Any,
    recorder: Any,
    dry_run: bool,
    today: date,
    feeds_by_since: dict[date, Any],
) -> Decimal | None:
    """Return the entry's fee-proven received quantity, booking it if ready."""
    execution_symbol = getattr(broker, "execution_symbol", None)
    if not callable(execution_symbol):
        return None
    symbol = execution_symbol(entry.symbol)

    def verified(meta: dict) -> Decimal | None:
        amount = exact_decimal(meta.get("fee_amount"))
        net_received = exact_decimal(meta.get("net_received_qty"))
        currency = meta.get("fee_currency")
        if booked_fee_is_consistent(
            symbol=symbol,
            side=entry.side,
            filled_qty=evidence.filled_qty,
            average_price=evidence.price,
            fee_amount=amount,
            fee_currency=currency if isinstance(currency, str) else None,
            net_received_qty=net_received,
        ):
            return net_received
        return None

    net_received = verified(entry.meta)
    if net_received is not None:
        return net_received

    read_feeds = getattr(broker, "fee_feeds", None)
    if not callable(read_feeds):
        return None
    since = _first_fill_bound(entry)
    if since not in feeds_by_since:
        try:
            feeds_by_since[since] = await read_feeds(since)
        except Exception:
            # The estimate remains a safe dispatch bound when fee evidence is
            # temporarily unreadable; a failed read never becomes proof.
            feeds_by_since[since] = None
    feeds = feeds_by_since[since]
    if feeds is None:
        return None

    match = match_crypto_fee(
        FeeLeg(evidence.broker_order_id, symbol, entry.side, evidence.filled_qty),
        fills=feeds.fills,
        activities=feeds.activities,
        read_since=feeds.since,
        today=today,
    )
    fee = None
    if match.booked:
        fee = {
            "fee_amount": format(match.amount, "f"),
            "fee_currency": match.currency,
            "net_received_qty": None
            if match.net_received_qty is None
            else format(match.net_received_qty, "f"),
        }
    if dry_run:
        entry.meta = (
            merge_fee_evidence(entry.meta, fee=fee, reason=match.reason) or entry.meta
        )
    else:
        store_fee = getattr(recorder, "record_fee_evidence", None)
        if not callable(store_fee):
            return None
        stored = await store_fee(
            entry.client_order_id,
            account_ref=broker.account_ref,
            fee=fee,
            reason=match.reason,
        )
        entry.meta = stored.meta
    return verified(entry.meta)


async def _persist_gross_exit(
    recorder: Any,
    entry: Any,
    evidence: FillEvidence,
    *,
    sold: Decimal,
    proceeds: Decimal,
    dry_run: bool,
    closed: bool = False,
    residual_qty: str = "unproven",
) -> None:
    """Persist gross P&L from proven sell fills without claiming receipt finality."""
    if dry_run or not sold:
        return
    pnl = proceeds - positive(evidence.price) * sold
    if entry.side == "short":
        pnl = -pnl
    await recorder.update(
        entry.client_order_id,
        status="closed" if closed else "filled",
        closed_at=datetime.now(UTC) if closed else None,
        exit_price=proceeds / sold,
        realized_pnl=pnl,
        meta={
            "pnl_basis": "gross_closed_quantity_excludes_fees_and_funding",
            "residual_qty": residual_qty,
        },
    )


async def close_due(
    *,
    venue: str,
    asof: datetime,
    broker: CryptoBroker,
    recorder: Any,
    dry_run: bool = True,
    confirm: bool = False,
) -> dict:
    if not dry_run:
        require_enabled(venue, confirm=confirm)
        if asof > datetime.now(UTC):
            raise ValueError("future close cutoff refused")
    entries = await recorder.list_due(
        venue=venue, asof=asof, account_ref=broker.account_ref
    )
    results = []
    feeds_by_since: dict[date, Any] = {}
    today = datetime.now(UTC).date()
    for entry in entries:
        try:
            if not entry.strategy_id.startswith(
                "rob1474.crypto."
            ) or entry.side not in {
                "buy",
                "short",
            }:
                continue
            if entry.status == "planned":
                # Planned alone proves no fill; never send an overdue entry here.
                results.append(
                    {
                        "client_order_id": entry.client_order_id,
                        "status": "entry_not_sent",
                    }
                )
                continue
            try:
                evidence = await broker.evidence(entry)
            except BinanceDemoOrderNotFound:
                horizon = entry.meta.get("horizon")
                start = (
                    entry.exit_due_at - timedelta(days=horizon)
                    if entry.exit_due_at is not None and isinstance(horizon, int)
                    else None
                )
                if not await _confirmed_absent(
                    recorder,
                    broker,
                    entry,
                    window_start=start,
                    all_rows=await recorder.list_orders(
                        venue=venue, account_ref=broker.account_ref
                    ),
                    dry_run=dry_run,
                ):
                    raise
                results.append(
                    {
                        "client_order_id": entry.client_order_id,
                        "status": "entry_rejected_absent"
                        if not dry_run
                        else "would_reject_absent",
                    }
                )
                continue
            if not dry_run:
                await _save(recorder, entry, evidence)
            if not evidence.terminal or evidence.filled_qty <= 0:
                results.append(
                    {
                        "client_order_id": entry.client_order_id,
                        "status": "entry_fill_pending",
                    }
                )
                continue
            all_rows = await recorder.list_orders(
                venue=venue, account_ref=broker.account_ref
            )
            legs = [
                r
                for r in all_rows
                if r.episode_id == entry.episode_id and r.side in {"sell", "cover"}
            ]
            sold, proceeds, pending = Decimal("0"), Decimal("0"), None
            in_flight = []
            planned_count = 0
            for leg in legs:
                if leg.status == "rejected" and (
                    leg.meta.get("no_order_sent") is True
                    or leg.meta.get("no_order_proven") is True
                ):
                    continue
                if leg.status == "planned":
                    planned_count += 1
                    pending = leg
                    continue
                try:
                    proof = await broker.evidence(leg)
                except BinanceDemoOrderNotFound:
                    if not await _confirmed_absent(
                        recorder,
                        broker,
                        leg,
                        window_start=entry.exit_due_at,
                        all_rows=all_rows,
                        dry_run=dry_run,
                    ):
                        raise
                    # Proven absent: no fill, no resend of this id. The residual
                    # is re-derived below and goes out under a new indexed id.
                    continue
                if not dry_run and leg.status != "closed":
                    await _save(recorder, leg, proof)
                sold += proof.filled_qty
                if proof.filled_qty:
                    proceeds += proof.filled_qty * positive(proof.price)
                if not proof.terminal:
                    in_flight.append(leg)
            if planned_count > 1:
                raise ValueError("multiple planned close legs require review")
            rules, price = (
                await broker.rules(entry.symbol),
                await broker.price(entry.symbol),
            )
            attributed_held = evidence.held_qty
            attribution_proven = attributed_held is not None
            if venue != "alpaca_paper_crypto" and attributed_held is None:
                attributed_held = evidence.filled_qty
                attribution_proven = True
            elif venue == "alpaca_paper_crypto" and attributed_held is None:
                attributed_held = await _booked_entry_net_for_exit(
                    entry,
                    evidence,
                    broker=broker,
                    recorder=recorder,
                    dry_run=dry_run,
                    today=today,
                    feeds_by_since=feeds_by_since,
                )
                attribution_proven = attributed_held is not None
            if attributed_held is None:
                try:
                    estimated = rules.floor(
                        evidence.filled_qty * Decimal("0.9975"), price
                    )
                    # Fee rounding is not documented. Bound it by hk 6890's
                    # accepted base-fee slack as well as the venue increment.
                    haircut = max(rules.step, BASE_FEE_SLACK)
                    if estimated <= haircut:
                        raise BelowVenueMinimum("safe estimate exhausted by haircut")
                    dispatch_cap = rules.floor(estimated - haircut, price)
                except BelowVenueMinimum:
                    await _persist_gross_exit(
                        recorder,
                        entry,
                        evidence,
                        sold=sold,
                        proceeds=proceeds,
                        dry_run=dry_run,
                    )
                    results.append(
                        {
                            "client_order_id": entry.client_order_id,
                            "status": "exit_quantity_unavailable",
                            "reason": "safe_estimate_below_minimum",
                        }
                    )
                    continue
                if sold >= dispatch_cap and not in_flight:
                    await _persist_gross_exit(
                        recorder,
                        entry,
                        evidence,
                        sold=sold,
                        proceeds=proceeds,
                        dry_run=dry_run,
                    )
                    results.append(
                        {
                            "client_order_id": entry.client_order_id,
                            "status": "net_received_unproven",
                            "reason": "receipt_evidence_required_to_close",
                            "residual_qty": "unknown",
                        }
                    )
                    continue
                remaining = dispatch_cap - sold
            else:
                held = attributed_held
                remaining = held - sold
                if remaining < 0:
                    await _persist_gross_exit(
                        recorder,
                        entry,
                        evidence,
                        sold=sold,
                        proceeds=proceeds,
                        dry_run=dry_run,
                        residual_qty="unknown",
                    )
                    results.append(
                        {
                            "client_order_id": entry.client_order_id,
                            "status": "exit_attribution_conflict",
                            "reason": "proven_sell_fills_exceed_net_received",
                            "residual_qty": "unknown",
                        }
                    )
                    continue
            await _persist_gross_exit(
                recorder,
                entry,
                evidence,
                sold=sold,
                proceeds=proceeds,
                dry_run=dry_run,
                residual_qty=str(remaining) if attribution_proven else "unproven",
            )
            if in_flight:
                results.append(
                    {
                        "client_order_id": in_flight[0].client_order_id,
                        "status": "close_pending",
                    }
                )
                continue
            sellable_remaining = remaining
            if venue == "alpaca_paper_crypto" and remaining:
                available = await broker.available_qty(entry)
                if available < remaining:
                    results.append(
                        {
                            "client_order_id": entry.client_order_id,
                            "status": "broker_qty_unavailable",
                            "reason": "broker_qty_unavailable",
                            "residual_qty": str(remaining),
                        }
                    )
                    continue
                sellable_remaining = min(remaining, available)
            qty = None
            if sellable_remaining:
                try:
                    qty = rules.floor(sellable_remaining, price)
                except BelowVenueMinimum:
                    # Only an actual residual after at least one proven exit is dust.
                    if not sold:
                        raise
                    if not attribution_proven:
                        results.append(
                            {
                                "client_order_id": entry.client_order_id,
                                "status": "net_received_unproven",
                                "reason": "receipt_evidence_required_to_close",
                                "residual_qty": "unknown",
                            }
                        )
                        continue
            if qty is not None:
                await broker.closeable(entry, qty)
                close_id = client_id(
                    entry.client_order_id, str(len(legs)), closing=True
                )
                close = OrderIntent(
                    strategy_id=entry.strategy_id,
                    venue=venue,
                    account_ref=entry.account_ref,
                    episode_id=entry.episode_id,
                    symbol=entry.symbol,
                    side="cover" if entry.side == "short" else "sell",
                    qty=qty,
                    notional=qty * price,
                    client_order_id=close_id,
                    exit_due_at=None,
                    meta={
                        "entry_client_order_id": entry.client_order_id,
                        "asof": entry.meta["asof"],
                        "baseline": BASELINE,
                        "version": "v1",
                    },
                )
                if dry_run:
                    preview = _output(
                        close if pending and pending.qty > qty else pending or close
                    )
                    if pending and pending.qty > qty:
                        preview["status"] = "would_replace_oversized_plan"
                    results.append(preview)
                    continue
                if venue == "alpaca_paper_crypto" and pending and pending.qty > qty:
                    retire = getattr(recorder, "retire_planned_exit", None)
                    if retire is None or not await retire(
                        pending.client_order_id,
                        reason="planned_exit_exceeds_attributed_quantity",
                    ):
                        results.append(
                            {
                                "client_order_id": pending.client_order_id,
                                "status": "exit_refused_quantity_exceeds_net_received",
                                "reason": "planned_exit_not_safely_retired",
                            }
                        )
                        continue
                    pending = None
                leg = pending or await recorder.record(close)
                await broker.closeable(entry, leg.qty)
                sent = await _send(recorder, broker, leg, confirm=confirm)
                if (
                    sent["status"] in {"preflight_refused", "rejected"}
                    and not sent["submitted"]
                ):
                    results.append(sent)
                    continue
                proof = await broker.evidence(leg)
                await _save(recorder, leg, proof)
                if not proof.terminal:
                    results.append(
                        {
                            "client_order_id": leg.client_order_id,
                            "status": "close_pending",
                        }
                    )
                    continue
                sold += proof.filled_qty
                if proof.filled_qty:
                    proceeds += proof.filled_qty * positive(proof.price)
                remaining -= proof.filled_qty
                await _persist_gross_exit(
                    recorder,
                    entry,
                    evidence,
                    sold=sold,
                    proceeds=proceeds,
                    dry_run=dry_run,
                    residual_qty=str(remaining) if attribution_proven else "unproven",
                )
                if not attribution_proven:
                    if remaining > 0:
                        try:
                            rules.floor(remaining, price)
                        except BelowVenueMinimum:
                            pass
                        else:
                            results.append(
                                {
                                    "client_order_id": leg.client_order_id,
                                    "status": "close_partial",
                                }
                            )
                            continue
                    results.append(
                        {
                            "client_order_id": entry.client_order_id,
                            "status": "net_received_unproven",
                            "reason": "receipt_evidence_required_to_close",
                            "residual_qty": "unknown",
                        }
                    )
                    continue
                try:
                    if remaining:
                        rules.floor(remaining, price)
                except BelowVenueMinimum:
                    pass  # unsellable, step/min-notional residual is reported below
                else:
                    if remaining:
                        results.append(
                            {
                                "client_order_id": leg.client_order_id,
                                "status": "close_partial",
                            }
                        )
                        continue
            if not dry_run and sold:
                await _persist_gross_exit(
                    recorder,
                    entry,
                    evidence,
                    sold=sold,
                    proceeds=proceeds,
                    dry_run=dry_run,
                    closed=not remaining,
                    residual_qty=str(remaining),
                )
            results.append(
                {
                    "client_order_id": entry.client_order_id,
                    "status": ("would_close" if dry_run else "closed")
                    if not remaining
                    else "dust_remaining",
                    "residual_qty": str(remaining),
                }
            )
        except Exception as exc:
            # Keep this episode blocked, while independent due episodes can exit.
            # Never turn an evidence error into permission to resend any leg.
            results.append(
                {
                    "client_order_id": entry.client_order_id,
                    "status": "unresolved",
                    "error_class": type(exc).__name__,
                }
            )
    return {"dry_run": dry_run, "orders": results}


#: Leg statuses after which the broker adds no fill (``planned`` was never sent).
_FINISHED_LEGS = ("filled", "canceled", "rejected", "closed")


async def refresh_fees(
    *,
    venue: str,
    broker: Any,
    recorder: Any,
    dry_run: bool = True,
    confirm: bool = False,
    today: date | None = None,
) -> dict:
    """Book the fees of closed Alpaca episodes and then their net P&L.

    Alpaca posts crypto fees after the day ends, so this runs after the close.
    It reads activity feeds and writes only fee and net P&L journal meta: no
    order is sent and no status, quantity or gross P&L changes. Re-running it
    never rewrites a booked fee or a recorded net P&L.
    """
    if venue != "alpaca_paper_crypto":
        raise ValueError("fee refresh is Alpaca paper crypto only")
    if not dry_run:
        require_enabled(venue, confirm=confirm)
    rows = await recorder.list_orders(venue=venue, account_ref=broker.account_ref)
    entries = [
        row
        for row in rows
        if row.strategy_id.startswith("rob1474.crypto.")
        and row.side == "buy"
        and row.status == "closed"
        and row.meta.get("net_pnl") is None
    ]
    if not entries:
        return {"dry_run": dry_run, "orders": []}
    today = today or datetime.now(UTC).date()
    entry_ids = {row.episode_id for row in entries}
    fee_candidates = [
        row
        for row in rows
        if row.episode_id in entry_ids
        and row.status in _FINISHED_LEGS
        and row.meta.get("fee_amount") is None
        and row.meta.get("fee_evidence_reason") not in RETIRED_FEE_REASONS
        and (filled := exact_decimal(row.meta.get("filled_qty"))) is not None
        and filled > 0
    ]
    entries_by_episode = {row.episode_id: row for row in entries}
    feeds = None
    if fee_candidates:
        feeds = await broker.fee_feeds(
            min(
                _first_leg_fill_bound(entries_by_episode[row.episode_id], row)
                for row in fee_candidates
            )
        )
    results = []
    for entry in entries:
        try:
            results.append(
                await _refresh_episode(
                    entry,
                    rows,
                    feeds,
                    broker=broker,
                    recorder=recorder,
                    dry_run=dry_run,
                    today=today,
                )
            )
        except Exception as exc:  # one episode never stops the others
            results.append(
                {
                    "client_order_id": entry.client_order_id,
                    "episode_id": entry.episode_id,
                    "status": "unresolved",
                    "reason": "episode_processing_error",
                    "error_class": type(exc).__name__,
                }
            )
    return {"dry_run": dry_run, "orders": results}


def _first_fill_bound(entry: Any) -> date:
    """A date no fill of this episode can precede (its decision day, less one)."""
    horizon = entry.meta.get("horizon")
    if entry.exit_due_at is None or not isinstance(horizon, int):
        return date(2015, 1, 1)
    return (entry.exit_due_at - timedelta(days=horizon + 1)).date()


def _first_leg_fill_bound(entry: Any, leg: Any) -> date:
    """Bound each exit from its due date; entry legs use their signal horizon."""
    if leg.side == "buy" or entry.exit_due_at is None:
        return _first_fill_bound(entry)
    return (entry.exit_due_at - timedelta(days=1)).date()


async def _refresh_episode(
    entry: Any,
    rows: list,
    feeds: Any | None,
    *,
    broker: Any,
    recorder: Any,
    dry_run: bool,
    today: date,
) -> dict:
    exits = [
        row for row in rows if row.episode_id == entry.episode_id and row.side == "sell"
    ]
    reason, legs, buy, sells = None, [], None, []
    for leg in (entry, *exits):
        if leg.status == "planned":
            continue
        filled = exact_decimal(leg.meta.get("filled_qty", "0"))
        if leg.status not in _FINISHED_LEGS:
            reason = reason or "exit_leg_unresolved"
            continue
        if filled is None or (leg is entry and filled <= 0):
            reason = reason or "fill_evidence_missing"
            continue
        if filled == 0:
            continue
        symbol = broker.execution_symbol(leg.symbol)
        meta = leg.meta
        match = None
        if meta.get("fee_amount") is None:
            stored_reason = meta.get("fee_evidence_reason")
            if stored_reason in RETIRED_FEE_REASONS:
                reason = reason or stored_reason
            elif feeds is None:
                reason = reason or "fee_unbooked"
            else:
                match = match_crypto_fee(
                    FeeLeg(leg.broker_order_id, symbol, leg.side, filled),
                    fills=feeds.fills,
                    activities=feeds.activities,
                    read_since=feeds.since,
                    today=today,
                )
                fee = None
                if match.booked:
                    fee = {
                        "fee_amount": format(match.amount, "f"),
                        "fee_currency": match.currency,
                        "net_received_qty": None
                        if match.net_received_qty is None
                        else format(match.net_received_qty, "f"),
                    }
                if dry_run:
                    meta = (
                        merge_fee_evidence(meta, fee=fee, reason=match.reason) or meta
                    )
                else:
                    stored = await recorder.record_fee_evidence(
                        leg.client_order_id,
                        account_ref=broker.account_ref,
                        fee=fee,
                        reason=match.reason,
                    )
                    meta = stored.meta
        amount = exact_decimal(meta.get("fee_amount"))
        net_received = exact_decimal(meta.get("net_received_qty"))
        legs.append(
            {
                "client_order_id": leg.client_order_id,
                "fee_amount": meta.get("fee_amount"),
                "fee_currency": meta.get("fee_currency"),
                "reason": meta.get("fee_evidence_reason"),
                "activity_type": getattr(match, "activity_type", None)
                if meta.get("fee_amount") is None
                else None,
                "activity_id": getattr(match, "activity_id", None)
                if meta.get("fee_amount") is None
                else None,
            }
        )
        if amount is None:
            reason = reason or "fee_unbooked"
        elif leg.entry_price is None:
            reason = reason or "fill_evidence_missing"
        elif not booked_fee_is_consistent(
            symbol=symbol,
            side=leg.side,
            filled_qty=filled,
            average_price=leg.entry_price,
            fee_amount=amount,
            fee_currency=meta.get("fee_currency"),
            net_received_qty=net_received,
        ):
            reason = reason or "fee_fill_mismatch"
        elif leg is entry:
            buy = (filled, leg.entry_price, net_received)
        else:
            sells.append((filled, leg.entry_price, amount))
    net_pnl = None
    if reason is None and buy is not None:
        value = round_trip_net_pnl(
            buy_qty=buy[0],
            buy_price=buy[1],
            buy_net_received_qty=buy[2],
            exits=sells,
        )
        if value is None:
            reason = "round_trip_incomplete"
        else:
            net_pnl = format(value, "f")
    if dry_run:
        final = merge_net_pnl(entry.meta, net_pnl=net_pnl, reason=reason) or entry.meta
    else:
        final = (
            await recorder.record_net_pnl(
                entry.client_order_id,
                account_ref=broker.account_ref,
                net_pnl=net_pnl,
                reason=reason,
            )
        ).meta
    return {
        "client_order_id": entry.client_order_id,
        "episode_id": entry.episode_id,
        "status": "net_pnl_recorded"
        if final.get("net_pnl") is not None
        else "net_pnl_unknown",
        "net_pnl": final.get("net_pnl"),
        "net_pnl_reason": final.get("net_pnl_reason"),
        "legs": legs,
    }

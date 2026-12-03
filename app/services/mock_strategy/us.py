"""Durable US paper episodes: frozen lists → entries → evidence-backed due exits."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from app.core.symbol import to_db_symbol
from app.models.mock_strategy import MockStrategyOrder
from app.monitoring.execution_metrics import execution_stage, record_execution_stage
from app.services.brokers.alpaca.exceptions import AlpacaPaperOrderNotFound
from app.services.brokers.alpaca.schemas import Asset, Order, OrderRequest
from app.services.mock_strategy.recorder import MockStrategyRecorder, OrderIntent
from app.services.mock_strategy.us_broker import PreDispatchRefusal, UsPaperBroker
from app.services.mock_strategy.us_signals import (
    BASELINES,
    UsSelection,
    client_order_id,
    session_times,
)
from app.services.mock_strategy.us_symbol_change import (
    effective_symbol,
    open_quantity,
)

VENUE = "alpaca_paper"
BROKER_TERMINAL = {"filled", "canceled", "expired", "rejected"}
BROKER_NONTERMINAL = {
    "new",
    "accepted",
    "pending_new",
    "partially_filled",
    "accepted_for_bidding",
    "done_for_day",
    "stopped",
    "suspended",
    "pending_replace",
    "pending_cancel",
    "replaced",
    "calculated",
    "held",
}


@dataclass(frozen=True)
class Plan:
    orders: tuple[OrderIntent, ...]
    skipped: tuple[dict, ...]


#: The ROB-1474 US strategy ids all start with this prefix. The ``alpaca_paper``
#: journal venue is shared with other executors (the level-plan mock executor,
#: hk 8212), whose limit-order rows this strategy must never read or finalize.
OWN_STRATEGY_PREFIX = "rob1474."


def own_rows(rows):
    """Only the rows ROB-1474 US owns, out of a venue-wide journal read."""
    return [r for r in rows if str(r.strategy_id).startswith(OWN_STRATEGY_PREFIX)]


def strategy_id(horizon: int) -> str:
    if horizon not in BASELINES:
        raise ValueError("horizon must be one of 1,3,5,10")
    return f"rob1474.us.{BASELINES[horizon]}.h{horizon}.v1"


def plan_orders(
    selection: UsSelection,
    assets: dict[str, Asset],
    *,
    account_ref: str,
    notional: Decimal = Decimal("10000"),
) -> Plan:
    if not notional.is_finite() or notional <= 0:
        raise ValueError("notional must be finite and positive")
    if {c.symbol for c in selection.up} & {c.symbol for c in selection.down}:
        raise ValueError("up and down lists must be disjoint")
    _, _, due = session_times(selection.asof, selection.horizon)
    orders, skipped, seen = [], [], set()
    for side, names in (("buy", selection.up), ("short", selection.down)):
        for candidate in names:
            symbol = to_db_symbol(candidate.symbol).upper()
            if (
                symbol in seen
                or not candidate.price.is_finite()
                or candidate.price <= 0
            ):
                raise ValueError("duplicate symbol or invalid sizing price")
            seen.add(symbol)
            asset = assets.get(symbol)
            reason = None
            if (
                asset is None
                or asset.asset_class != "us_equity"
                or asset.status != "active"
                or not asset.tradable
            ):
                reason = "not_tradable_us_equity"
            elif side == "short" and not (asset.shortable and asset.easy_to_borrow):
                reason = "not_easy_to_borrow"
            if reason:
                skipped.append({"symbol": symbol, "side": side, "reason": reason})
                continue
            assert asset is not None
            fractional = side == "buy" and asset.fractionable
            qty = (
                None
                if fractional
                else (notional / candidate.price).to_integral_value(rounding=ROUND_DOWN)
            )
            if qty == 0:
                skipped.append(
                    {"symbol": symbol, "side": side, "reason": "less_than_one_share"}
                )
                continue
            coid = client_order_id(
                selection.strategy_id, selection.asof, symbol, side, selection.horizon
            )
            orders.append(
                OrderIntent(
                    strategy_id=selection.strategy_id,
                    venue=VENUE,
                    account_ref=account_ref,
                    episode_id=coid,
                    symbol=symbol,
                    side=side,
                    qty=qty,
                    notional=notional if fractional else None,
                    client_order_id=coid,
                    exit_due_at=due,
                    meta={
                        "asof": selection.asof.isoformat(),
                        "signal_date": selection.signal_date.isoformat(),
                        "horizon": selection.horizon,
                        "baseline": BASELINES[selection.horizon],
                        "input_sha256": selection.input_sha256,
                        **(
                            {
                                "universe_observed_at": selection.universe_observed_at.isoformat()
                            }
                            if selection.universe_observed_at is not None
                            else {}
                        ),
                        "role": "entry",
                        "notional_per_name": str(notional),
                        "top_n": len(selection.up),
                        "sizing_price": str(candidate.price),
                        "sizing_basis": "previous_session_close",
                        "order_type": "market",
                        "time_in_force": "day",
                    },
                )
            )
    return Plan(tuple(orders), tuple(skipped))


def order_request(row: OrderIntent | MockStrategyOrder) -> OrderRequest:
    return OrderRequest(
        symbol=effective_symbol(row),
        qty=row.qty,
        notional=row.notional,
        side="sell" if row.side in {"short", "sell"} else "buy",
        type="market",
        time_in_force="day",
        client_order_id=row.client_order_id,
    )


def projection(row: OrderIntent | MockStrategyOrder) -> dict:
    return {
        "client_order_id": row.client_order_id,
        "strategy_id": row.strategy_id,
        "account_ref": row.account_ref,
        "episode_id": row.episode_id,
        "symbol": row.symbol,
        "side": row.side,
        "qty": str(row.qty) if row.qty is not None else None,
        "notional": str(row.notional) if row.notional is not None else None,
        "exit_due_at": row.exit_due_at.isoformat() if row.exit_due_at else None,
        "status": getattr(row, "status", "dry_run"),
        "broker_status": row.meta.get("broker_status"),
        "filled_qty": row.meta.get("filled_qty"),
        # Only a journaled ticker change adds a key; other rows are unchanged.
        **(
            {"symbol_change": row.meta["symbol_change"]}
            if "symbol_change" in row.meta
            else {}
        ),
    }


def _verdict_view(verdict: dict) -> dict:
    """Operator-facing mapping outcome (no evidence blob when refused)."""
    keys = ("from", "to", "applied", "reason")
    return {k: verdict[k] for k in keys if k in verdict}


class UsPaperStrategy:
    def __init__(self, recorder: MockStrategyRecorder, broker: UsPaperBroker):
        self.recorder = recorder
        self.broker = broker

    async def run(
        self,
        *,
        asof: date,
        selection: Callable[[], UsSelection],
        horizon: int = 5,
        notional: Decimal = Decimal("10000"),
        top_n: int = 10,
        confirm: bool = False,
    ) -> dict:
        if confirm is not True:
            raise ValueError("confirm=True required")
        account = await self.broker.preflight(asof)
        async with self.recorder.account_lock(venue=VENUE, account_ref=account):
            existing = await self.recorder.list_orders(
                venue=VENUE, account_ref=account, strategy_id=strategy_id(horizon)
            )
            rows = [
                r
                for r in existing
                if r.meta.get("asof") == asof.isoformat() and r.side in {"buy", "short"}
            ]
            skipped = []
            if rows:
                if any(
                    Decimal(r.meta["notional_per_name"]) != notional
                    or r.meta["top_n"] != top_n
                    for r in rows
                ):
                    raise ValueError("run parameters differ from the committed plan")
            else:
                signals = selection()
                if (
                    signals.asof != asof
                    or signals.horizon != horizon
                    or len(signals.up) != top_n
                    or len(signals.down) != top_n
                ):
                    raise ValueError("selection does not match run")
                plan = plan_orders(
                    signals,
                    await self.broker.assets(),
                    account_ref=account,
                    notional=notional,
                )
                rows = await self.recorder.record_many(plan.orders)
                skipped = list(plan.skipped)
            outcomes = [
                await self._execute(row, asof)
                for row in rows
                if row.status not in {"closed", "canceled", "rejected"}
            ]
            return {
                "venue": VENUE,
                "asof": asof.isoformat(),
                "strategy_id": strategy_id(horizon),
                "orders": outcomes,
                "skipped": skipped,
                "plan_orders": len(rows),
            }

    def _observation(self, row: MockStrategyOrder, order: Order, fills=()) -> dict:
        request = order_request(row)
        if (
            order.client_order_id != row.client_order_id
            or to_db_symbol(order.symbol).upper() != request.symbol
            or order.side != request.side
            or order.type != "market"
            or order.time_in_force != "day"
            or not order.id
            or (row.broker_order_id is not None and row.broker_order_id != order.id)
            or (row.qty is not None and order.qty != row.qty)
            or (row.notional is not None and order.notional != row.notional)
        ):
            raise ValueError("broker order evidence mismatch")
        qty = order.filled_qty
        if (
            qty is None
            or not qty.is_finite()
            or qty < 0
            or (row.qty is not None and qty > row.qty)
        ):
            raise ValueError("invalid broker fill quantity")
        matching_fills = [fill for fill in fills if fill.order_id == order.id]
        if any(
            fill.qty is None
            or fill.price is None
            or not fill.qty.is_finite()
            or fill.qty <= 0
            or not fill.price.is_finite()
            or fill.price <= 0
            or fill.side != order.side
            for fill in matching_fills
        ):
            raise ValueError("invalid broker fill activity")
        fill_qty = sum((fill.qty for fill in matching_fills), Decimal(0))
        if matching_fills and fill_qty != qty:
            raise ValueError("broker fill activities do not match cumulative quantity")
        activity_price = (
            sum((fill.qty * fill.price for fill in matching_fills), Decimal(0))
            / fill_qty
            if matching_fills
            else None
        )
        price = activity_price or order.filled_avg_price
        if qty > 0 and (price is None or not price.is_finite() or price <= 0):
            raise ValueError("broker fill price missing")
        if order.status == "filled" and qty <= 0:
            raise ValueError("filled order has no fill evidence")
        if order.status not in BROKER_TERMINAL | BROKER_NONTERMINAL:
            raise ValueError("unsupported broker lifecycle status")
        previous_qty = Decimal(row.meta.get("filled_qty", "0"))
        if qty < previous_qty:
            raise ValueError("broker cumulative fill quantity regressed")
        if qty > 0:
            status = "filled" if order.status == "filled" else "partially_filled"
        elif order.status in BROKER_TERMINAL:
            status = "rejected" if order.status == "rejected" else "canceled"
        else:
            status = "accepted"
        fill_time = order.filled_at
        fill_time_basis = (
            "broker_filled_at" if fill_time is not None else "observed_snapshot"
        )
        if fill_time is None and matching_fills:
            activity_time = max(
                (
                    fill.transaction_time
                    for fill in matching_fills
                    if fill.transaction_time
                ),
                default=None,
            )
            if activity_time is not None:
                fill_time = activity_time
                fill_time_basis = "broker_activity_time"
        previous_qty = Decimal(row.meta.get("filled_qty", "0"))
        if qty > 0 and fill_time is None and qty == previous_qty:
            prior_time = row.meta.get("filled_at")
            if prior_time:
                fill_time = datetime.fromisoformat(prior_time)
                fill_time_basis = row.meta.get("fill_time_basis") or "observed_snapshot"
        observed = datetime.now(UTC)
        effective_fill_time = fill_time or observed
        if price is not None:
            price = price.quantize(
                Decimal("0.000000000000000001"), rounding=ROUND_HALF_UP
            )
        return {
            "status": status,
            "broker_order_id": order.id,
            "opened_at": effective_fill_time
            if qty > 0 and row.side in {"buy", "short"} and row.opened_at is None
            else None,
            "entry_price": price if qty > 0 and row.side in {"buy", "short"} else None,
            "exit_price": price if qty > 0 and row.side in {"sell", "cover"} else None,
            "meta": {
                "filled_qty": str(qty),
                "broker_status": order.status,
                "broker_terminal": order.status in BROKER_TERMINAL,
                "filled_at": effective_fill_time.isoformat() if qty > 0 else None,
                "fill_time_basis": fill_time_basis if qty > 0 else None,
                "evidence_observed_at": observed.isoformat(),
            },
        }

    async def _observe(
        self, row: MockStrategyOrder, order: Order, fills=()
    ) -> MockStrategyOrder:
        update = self._observation(row, order, fills)
        return await self.recorder.update(
            row.client_order_id,
            status=update["status"],
            broker_order_id=update["broker_order_id"],
            opened_at=update["opened_at"],
            entry_price=update["entry_price"],
            exit_price=update["exit_price"],
            meta=update["meta"],
        )

    @staticmethod
    def _observation_changes(row: MockStrategyOrder, update: dict) -> bool:
        return any(
            (
                row.status != update["status"],
                row.broker_order_id != update["broker_order_id"],
                update["opened_at"] is not None
                and row.opened_at != update["opened_at"],
                update["entry_price"] is not None
                and row.entry_price != update["entry_price"],
                update["exit_price"] is not None
                and row.exit_price != update["exit_price"],
                any(
                    row.meta.get(key) != value
                    for key, value in update["meta"].items()
                    if key != "evidence_observed_at"
                ),
            )
        )

    async def refresh(self, *, dry_run: bool = False) -> dict:
        """Refresh accepted Alpaca paper legs using GET-only broker evidence."""
        account = await self.broker.refresh_account_ref()
        async with self.recorder.account_lock(venue=VENUE, account_ref=account):
            rows = own_rows(
                await self.recorder.list_open(venue=VENUE, account_ref=account)
            )
            results = []
            candidate_episode_ids = {
                row.episode_id
                for row in rows
                if row.status in {"accepted", "partially_filled", "filled"}
            }
            for row in rows:
                if row.status not in {"accepted", "partially_filled", "filled"}:
                    continue
                order = await self.broker.lookup_for_refresh(row.client_order_id)
                if order is None:
                    results.append(
                        {
                            **projection(row),
                            "changed": False,
                            "reason": "order_not_found",
                        }
                    )
                    continue
                fills = await self.broker.fills_for_order(order)
                update = self._observation(row, order, fills)
                changed = self._observation_changes(row, update)
                if changed and not dry_run:
                    row = await self.recorder.update(
                        row.client_order_id,
                        status=update["status"],
                        broker_order_id=update["broker_order_id"],
                        opened_at=update["opened_at"],
                        entry_price=update["entry_price"],
                        exit_price=update["exit_price"],
                        meta=update["meta"],
                    )
                results.append(
                    {
                        **projection(row),
                        "changed": changed,
                        "would_change": (
                            {
                                **update,
                                "opened_at": update["opened_at"].isoformat()
                                if update["opened_at"]
                                else None,
                                "entry_price": str(update["entry_price"])
                                if update["entry_price"] is not None
                                else None,
                                "exit_price": str(update["exit_price"])
                                if update["exit_price"] is not None
                                else None,
                            }
                            if dry_run and changed
                            else None
                        ),
                    }
                )
            if not dry_run:
                all_rows = own_rows(
                    await self.recorder.list_orders(venue=VENUE, account_ref=account)
                )
                for episode_id in candidate_episode_ids:
                    episode_rows = [
                        item for item in all_rows if item.episode_id == episode_id
                    ]
                    entry = next(
                        (
                            item
                            for item in episode_rows
                            if item.side in {"buy", "short"}
                        ),
                        None,
                    )
                    exits = [
                        item for item in episode_rows if item.side in {"sell", "cover"}
                    ]
                    if (
                        entry is None
                        or entry.status not in {"filled", "partially_filled"}
                        or entry.meta.get("broker_terminal") is not True
                        or not exits
                    ):
                        continue
                    try:
                        quantity = Decimal(entry.meta.get("filled_qty", "0"))
                    except (InvalidOperation, TypeError, ValueError):
                        continue
                    if quantity > 0 and entry.entry_price is not None:
                        await self._finalize_refreshed_entry(
                            entry, episode_rows, quantity
                        )
                for result in results:
                    current = await self.recorder.get(result["client_order_id"])
                    if current is not None:
                        result.update(projection(current))
            return {"venue": VENUE, "dry_run": dry_run, "orders": results}

    async def _finalize_refreshed_entry(
        self,
        entry: MockStrategyOrder,
        episode_rows: list[MockStrategyOrder],
        qty: Decimal,
    ) -> bool:
        """Close only a fully evidenced existing exit chain; never dispatch here."""
        side = "sell" if entry.side == "buy" else "cover"
        exits = [row for row in episode_rows if row.side in {"sell", "cover"}]
        if any(
            type(row.meta.get("exit_leg", 0)) is not int
            or row.meta.get("exit_leg", 0) < 0
            for row in exits
        ):
            return False
        exits.sort(key=lambda row: row.meta.get("exit_leg", 0))
        if not exits or [row.meta.get("exit_leg", 0) for row in exits] != list(
            range(len(exits))
        ):
            return False
        filled = Decimal(0)
        proceeds = Decimal(0)
        for index, leg in enumerate(exits):
            if (
                leg.side != side
                or leg.client_order_id != self._exit_id(entry, side, index)
                or leg.meta.get(
                    "entry_client_order_id",
                    entry.client_order_id if index == 0 else None,
                )
                != entry.client_order_id
            ):
                return False
            evidence = self._exit_fill(leg)
            if leg.qty != qty - filled or evidence is None or evidence[0] > leg.qty:
                return False
            filled += evidence[0]
            proceeds += evidence[1]
        if filled != qty or entry.entry_price is None:
            return False
        now = datetime.now(UTC)
        for leg in exits:
            if leg.status in {"filled", "partially_filled"}:
                await self.recorder.update(
                    leg.client_order_id, status="closed", closed_at=now
                )
        pnl = (proceeds - entry.entry_price * qty) * (1 if entry.side == "buy" else -1)
        await self.recorder.update(
            entry.client_order_id,
            status="closed",
            closed_at=now,
            exit_price=proceeds / qty,
            realized_pnl=pnl,
        )
        return True

    async def _execute(
        self, row: MockStrategyOrder, asof: date, change: dict | None = None
    ) -> dict:
        venue = "alpaca"
        record_execution_stage(
            venue=venue,
            market="us",
            account_kind="mock",
            stage="receive",
            outcome="success",
            duration_seconds=0.0,
        )
        detect_started_at = time.perf_counter()
        planned = row.status == "planned"
        record_execution_stage(
            venue=venue,
            market="us",
            account_kind="mock",
            stage="detect",
            outcome="success" if planned else "blocked",
            duration_seconds=time.perf_counter() - detect_started_at,
        )
        if row.status != "planned":
            return projection(await self._refresh(row))
        if row.side in {"sell", "cover"}:
            # A journaled mapping is only honored when this run re-verified it.
            journaled = row.meta.get("symbol_change")
            if change is not None and journaled is None:
                await self.recorder.record_symbol_change(row.client_order_id, change)
                row = await self.recorder.get(row.client_order_id)
                assert row is not None
            elif journaled is not None and (
                change is None
                or (journaled.get("from"), journaled.get("to"))
                != (change["from"], change["to"])
            ):
                return {**projection(row), "reason": "symbol_change_not_verified"}
        request = order_request(row)
        gate_started_at = time.perf_counter()
        try:
            await self.broker.prepare(request, side=row.side, asof=asof, confirm=True)
        except PreDispatchRefusal:
            record_execution_stage(
                venue=venue,
                market="us",
                account_kind="mock",
                stage="gate",
                outcome="blocked",
                duration_seconds=time.perf_counter() - gate_started_at,
            )
            return {**projection(row), "reason": "pre_dispatch_refused"}
        if not await self.recorder.claim(row.client_order_id):
            record_execution_stage(
                venue=venue,
                market="us",
                account_kind="mock",
                stage="gate",
                outcome="blocked",
                duration_seconds=time.perf_counter() - gate_started_at,
            )
            current = await self.recorder.get(row.client_order_id)
            assert current is not None
            return projection(current)
        record_execution_stage(
            venue=venue,
            market="us",
            account_kind="mock",
            stage="gate",
            outcome="success",
            duration_seconds=time.perf_counter() - gate_started_at,
        )
        try:
            with execution_stage(
                venue=venue,
                market="us",
                account_kind="mock",
                stage="broker_accept",
            ) as broker_observation:
                order = await self.broker.submit(
                    request, side=row.side, asof=asof, confirm=True
                )
                if not order.id:
                    broker_observation.mark("uncertain")
            with execution_stage(
                venue=venue,
                market="us",
                account_kind="mock",
                stage="fill_reconcile",
            ) as fill_observation:
                observed = await self._observe(row, order)
                if observed.status in {"sending", "uncertain"}:
                    fill_observation.mark("uncertain")
            return projection(observed)
        except PreDispatchRefusal:
            # Late guard refusal has positive no-POST proof. Never reset the
            # committed claim; a due close may create a new indexed leg instead.
            return projection(
                await self.recorder.update(
                    row.client_order_id,
                    status="rejected",
                    meta={
                        "no_order_proven": True,
                        "broker_terminal": True,
                        "filled_qty": "0",
                        "broker_status": "pre_dispatch_refused",
                    },
                )
            )
        except Exception:
            # A timeout, bad echo, or failed result commit never grants
            # another POST. The committed sending fence survives a DB outage.
            return projection(
                await self.recorder.update(row.client_order_id, status="uncertain")
            )

    async def _refresh(self, row: MockStrategyOrder) -> MockStrategyOrder:
        if row.status in {"planned", "closed", "canceled", "rejected"}:
            return row
        pending = row.status in {"sending", "uncertain"}
        unbound = pending and row.broker_order_id is None
        try:
            order = await self.broker.lookup(row.client_order_id)
            if order is None:
                return row
            return await self._observe(row, order)
        except AlpacaPaperOrderNotFound:
            if unbound:
                return await self.recorder.confirm_alpaca_absence(
                    row.client_order_id, account_ref=row.account_ref
                )
            return row
        except Exception:
            if pending:
                return row
            return await self.recorder.update(row.client_order_id, status="uncertain")

    async def _refresh_before_close(
        self, row: MockStrategyOrder
    ) -> tuple[MockStrategyOrder, bool]:
        was_pending = row.status in {"sending", "uncertain"}
        current = await self._refresh(row)
        recovered_order = (
            was_pending
            and current.broker_order_id is not None
            and current.status not in {"sending", "uncertain"}
        )
        return current, recovered_order

    async def _verify_symbol_changes(
        self, account: str, due: list[MockStrategyOrder], changes: dict[str, str]
    ) -> dict[str, dict]:
        """Per declared OLD=NEW with a due episode: broker proof or a refusal."""
        rows = own_rows(
            await self.recorder.list_orders(venue=VENUE, account_ref=account)
        )
        verdicts = {}
        for old, new in changes.items():
            verdict = {"from": old, "to": new, "applied": False}
            verdicts[old] = verdict
            if old not in {entry.symbol for entry in due}:
                verdict["reason"] = "no_due_episode"
                continue
            quantity = open_quantity(rows, old)
            if isinstance(quantity, str):
                verdict["reason"] = quantity
                continue
            side, required = quantity
            try:
                evidence = await self.broker.verify_symbol_change(
                    old, new, side, required
                )
            except PreDispatchRefusal as exc:
                verdict["reason"] = str(exc)
                continue
            verdict.update(
                applied=True,
                basis="operator_declared_broker_verified",
                verified_at=datetime.now(UTC).isoformat(),
                evidence=evidence,
            )
        return verdicts

    async def _due_outcome(
        self,
        entry: MockStrategyOrder,
        asof: date,
        change: dict | None,
        *,
        dispatch: bool,
    ) -> dict:
        try:
            entry, recovered = await self._refresh_before_close(entry)
            if recovered:
                return {**projection(entry), "reason": "order_recovered_this_run"}
            qty = Decimal(entry.meta.get("filled_qty", "0"))
            if (
                entry.status not in {"filled", "partially_filled"}
                or not entry.meta.get("broker_terminal")
                or qty <= 0
                or entry.entry_price is None
            ):
                return {**projection(entry), "reason": "entry_not_terminal_with_fill"}
            return await self._close_entry(entry, qty, asof, change, dispatch=dispatch)
        except Exception as exc:
            return {
                **projection(entry),
                "episode_status": "unresolved",
                "error_class": type(exc).__name__,
            }

    async def close_due(
        self,
        *,
        asof: date,
        confirm: bool = False,
        symbol_changes: dict[str, str] | None = None,
    ) -> dict:
        if confirm is not True:
            raise ValueError("confirm=True required")
        account = await self.broker.preflight(asof)
        start, _, _ = session_times(asof)
        outcomes = []
        async with self.recorder.account_lock(venue=VENUE, account_ref=account):
            due = own_rows(
                await self.recorder.list_due(
                    venue=VENUE, account_ref=account, asof=start
                )
            )
            verdicts = (
                await self._verify_symbol_changes(account, due, symbol_changes)
                if symbol_changes
                else {}
            )
            for entry in due:
                verdict = verdicts.get(entry.symbol)
                change = verdict if verdict and verdict["applied"] else None
                outcome = await self._due_outcome(
                    entry,
                    asof,
                    change,
                    # A declared but unproven mapping may reconcile what was
                    # already sent, but must never create or send a leg.
                    dispatch=not (verdict and change is None),
                )
                if verdict:
                    # The order's own `symbol_change` is the journaled mapping;
                    # this invocation's decision is reported beside it.
                    outcome["symbol_change_verdict"] = _verdict_view(verdict)
                outcomes.append(outcome)
        result = {"venue": VENUE, "asof": asof.isoformat(), "orders": outcomes}
        if verdicts:
            result["symbol_changes"] = [_verdict_view(v) for v in verdicts.values()]
        return result

    @staticmethod
    def _exit_id(entry: MockStrategyOrder, side: str, leg: int) -> str:
        # Leg zero retains the original ID, including already persisted exits.
        return client_order_id(
            entry.strategy_id,
            date.fromisoformat(entry.meta["asof"]),
            entry.symbol,
            side if leg == 0 else f"{side}:{leg}",
            entry.meta["horizon"],
        )

    @staticmethod
    def _exit_fill(leg: MockStrategyOrder) -> tuple[Decimal, Decimal] | None:
        if (
            leg.status
            not in {"filled", "partially_filled", "closed", "canceled", "rejected"}
            or leg.meta.get("broker_terminal") is not True
        ):
            return None
        try:
            qty = Decimal(leg.meta["filled_qty"])
        except (KeyError, InvalidOperation, TypeError):
            return None
        if not qty.is_finite() or qty < 0 or leg.qty is None or qty > leg.qty:
            return None
        if not leg.broker_order_id and not (
            leg.status == "rejected"
            and leg.meta.get("no_order_proven") is True
            and qty == 0
        ):
            return None
        if qty == 0:
            return (qty, Decimal(0)) if leg.status in {"canceled", "rejected"} else None
        if (
            leg.exit_price is None
            or not leg.exit_price.is_finite()
            or leg.exit_price <= 0
        ):
            return None
        return qty, qty * leg.exit_price

    async def _close_entry(
        self,
        entry: MockStrategyOrder,
        qty: Decimal,
        asof: date,
        change: dict | None = None,
        dispatch: bool = True,
    ) -> dict:
        side = "sell" if entry.side == "buy" else "cover"
        legs = [
            row
            for row in await self.recorder.list_orders(
                venue=VENUE,
                account_ref=entry.account_ref,
                strategy_id=entry.strategy_id,
            )
            if row.episode_id == entry.episode_id and row.side in {"sell", "cover"}
        ]
        for leg in legs:
            index = leg.meta.get("exit_leg", 0)
            if (
                type(index) is not int
                or index < 0
                or leg.side != side
                or leg.meta.get(
                    "entry_client_order_id",
                    entry.client_order_id if index == 0 else None,
                )
                != entry.client_order_id
                or leg.client_order_id != self._exit_id(entry, side, index)
            ):
                return {
                    **projection(entry),
                    "episode_status": "awaiting_close_evidence",
                    "reason": "exit_identity_invalid",
                }
        legs.sort(key=lambda row: row.meta.get("exit_leg", 0))
        if [row.meta.get("exit_leg", 0) for row in legs] != list(range(len(legs))):
            return {
                **projection(entry),
                "episode_status": "awaiting_close_evidence",
                "reason": "exit_sequence_invalid",
            }
        filled, proceeds = Decimal(0), Decimal(0)
        submitted = False
        recovered_order = False
        outcome = projection(entry)
        for index, leg in enumerate(legs):
            if leg.qty != qty - filled or leg.notional is not None:
                return {
                    **projection(leg),
                    "episode_status": "awaiting_close_evidence",
                    "reason": "exit_quantity_conflict",
                }
            if leg.status == "planned":
                if index != len(legs) - 1:
                    return {
                        **projection(leg),
                        "episode_status": "awaiting_close_evidence",
                        "reason": "exit_sequence_invalid",
                    }
                if recovered_order:
                    return {
                        **projection(leg),
                        "episode_status": "awaiting_close_evidence",
                        "reason": "order_recovered_this_run",
                    }
                if not dispatch:
                    return {
                        **projection(leg),
                        "episode_status": "awaiting_close_evidence",
                        "reason": "symbol_change_refused",
                    }
                outcome = await self._execute(leg, asof, change)
                submitted = True
                leg = await self.recorder.get(leg.client_order_id)
                assert leg is not None
            else:
                leg, recovered = await self._refresh_before_close(leg)
                outcome = projection(leg)
                recovered_order |= recovered
            evidence = self._exit_fill(leg)
            if evidence is None:
                return {**outcome, "episode_status": "awaiting_close_evidence"}
            filled += evidence[0]
            proceeds += evidence[1]
        # At most one planned/new leg is attempted per entry per invocation.
        # Every prior leg must first have terminal, positive evidence.
        if filled < qty and not submitted and (recovered_order or not dispatch):
            return {
                **outcome,
                "episode_status": "awaiting_close_evidence",
                "reason": (
                    "order_recovered_this_run"
                    if recovered_order
                    else "symbol_change_refused"
                ),
            }
        if filled < qty and not submitted:
            index = len(legs)
            leg = await self.recorder.record(
                OrderIntent(
                    strategy_id=entry.strategy_id,
                    venue=VENUE,
                    account_ref=entry.account_ref,
                    episode_id=entry.episode_id,
                    symbol=entry.symbol,
                    side=side,
                    qty=qty - filled,
                    notional=None,
                    client_order_id=self._exit_id(entry, side, index),
                    exit_due_at=None,
                    meta={
                        "asof": entry.meta["asof"],
                        "horizon": entry.meta["horizon"],
                        "role": "exit",
                        "entry_client_order_id": entry.client_order_id,
                        "exit_leg": index,
                    },
                )
            )
            legs.append(leg)
            outcome = await self._execute(leg, asof, change)
            leg = await self.recorder.get(leg.client_order_id)
            assert leg is not None
            evidence = self._exit_fill(leg)
            if evidence is None:
                return {**outcome, "episode_status": "awaiting_close_evidence"}
            filled += evidence[0]
            proceeds += evidence[1]
        if filled != qty:
            return {
                **outcome,
                "episode_status": "awaiting_close_evidence",
                "remaining_qty": str(qty - filled),
            }
        assert entry.entry_price is not None
        pnl = (proceeds - entry.entry_price * qty) * (1 if entry.side == "buy" else -1)
        now = datetime.now(UTC)
        for leg in legs:
            current = await self.recorder.get(leg.client_order_id)
            assert current is not None
            if current.status in {"filled", "partially_filled"}:
                await self.recorder.update(
                    leg.client_order_id, status="closed", closed_at=now
                )
        await self.recorder.update(
            entry.client_order_id,
            status="closed",
            closed_at=now,
            exit_price=proceeds / qty,
            realized_pnl=pnl,
        )
        return {**outcome, "episode_status": "closed", "realized_pnl": str(pnl)}

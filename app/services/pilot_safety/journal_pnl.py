"""Per-pilot journal P&L readers (hk 7441).

Read-only views over the pilot journals. Each reader mirrors the pilot's
own accounting semantics so the numbers mean the same thing the pilot's own
loss gates mean:

* P2 ``review.kis_live_p2_nxt_events`` — ``gross_realized_pnl`` carried in
  ``filled`` payloads less recorded broker fees and taxes (or the journal's
  conservative cost reserve when those fields are incomplete), in KRW.
* P6 ``review.kis_us_daymarket_pilot_events`` — same shape in USD, via the
  pilot's own ``reserve_leg_cost``/``_fee`` helpers.
* P5 ``review.bithumb_pilot_events`` — realized is net sale proceeds
  less the recorded claim basis and all fill fees, in KRW. Open lots =
  terminal buy fills minus terminal sell fills per market.
* P4 USD-M journal — ``claim:``/``outcome:`` pairs like
  the runner's ``holdings()``; realized on the closed portion of each exit in
  USDT (treated as USD).
* P7 Spot journal — lifetime net from its evidence-first projection in USDT;
  open orders and fees with no proven USDT value remain unknown.

A pilot whose journal cannot be read or parsed produces a ledger with
``realized=None`` — unknown, never zero — so callers fail closed.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import text

from app.services.brokers.binance.spot_live_pilot.projection import project
from app.services.brokers.binance.usdm_live_pilot.config import (
    INCOME_START,
    P4_EVENTS_TABLE,
    P4_VENUE,
)


@dataclass(frozen=True, slots=True)
class OpenLot:
    pilot: str
    venue: str
    symbol: str
    quantity: Decimal  # signed: negative = short (P4)
    entry_price: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class PilotLedger:
    pilot: str
    realized: Decimal | None  # None = unknown → fail closed
    currency: str
    open_lots: tuple[OpenLot, ...] = field(default_factory=tuple)
    unknown_reasons: tuple[str, ...] = field(default_factory=tuple)
    income_through: datetime | None = None


def _dec(value: Any) -> Decimal:
    """Exact decimal from a journal-carried string/int; NaN/Inf refused."""
    if isinstance(value, bool) or value is None:
        raise InvalidOperation
    result = Decimal(str(value))
    if not result.is_finite():
        raise InvalidOperation
    return result


def _payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        return json.loads(raw)
    raise ValueError("journal payload is not an object")


def _unknown(pilot: str, currency: str, reason: str) -> PilotLedger:
    return PilotLedger(
        pilot=pilot,
        realized=None,
        currency=currency,
        open_lots=(),
        unknown_reasons=(reason,),
    )


# ---------------------------------------------------------------- P2 (KRW)


async def _read_rows(session, statement, params=None):
    savepoint = getattr(session, "begin_nested", None)
    if savepoint is None:
        return await session.execute(statement, params)
    async with savepoint():
        return await session.execute(statement, params)


async def p2_ledger(session) -> PilotLedger:
    try:
        rows = (
            await _read_rows(
                session,
                text(
                    "SELECT signal_id, kind, at, payload "
                    "FROM review.kis_live_p2_nxt_events ORDER BY seq"
                ),
            )
        ).all()
    except Exception as exc:
        return _unknown("p2", "KRW", f"p2_journal_unreadable:{type(exc).__name__}")

    try:
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for signal_id, kind, _at, raw in rows:
            if kind not in {"kill", "buy_ceiling"}:
                groups[signal_id].append((kind, _payload(raw)))

        gross = Decimal(0)
        costs = Decimal(0)
        reasons: list[str] = []
        for signal_id, group in groups.items():
            claim_kind, _ = group[0]
            if claim_kind != "claim":
                continue
            fill = next((p for k, p in group if k == "filled"), None)
            if fill is None:
                if not any(kind in {"rejected", "cancelled"} for kind, _ in group):
                    reasons.append(f"p2_unresolved:{signal_id}")
                continue
            latest = group[-1][1] if group[-1][0] == "cost_update" else fill
            try:
                gross += _dec(fill["gross_realized_pnl"])
                fee = latest.get("broker_fee")
                tax = latest.get("broker_tax")
                gate = (
                    _dec(fee) + _dec(tax)
                    if fee is not None and tax is not None
                    else latest.get("loss_gate_cost")
                )
                if gate is None:
                    reasons.append(f"p2_fill_without_cost:{signal_id}")
                else:
                    costs += _dec(gate)
            except (KeyError, InvalidOperation):
                reasons.append(f"p2_fill_unparsed:{signal_id}")
        return PilotLedger(
            pilot="p2",
            realized=None if reasons else gross - costs,
            currency="KRW",
            unknown_reasons=tuple(reasons),
        )
    except Exception as exc:
        return _unknown("p2", "KRW", f"p2_ledger_failed:{type(exc).__name__}")


# ---------------------------------------------------------------- P6 (USD)


async def p6_ledger(session) -> PilotLedger:
    from app.services.kis_us_daymarket_pilot.limits import reserve_leg_cost

    try:
        rows = (
            await _read_rows(
                session,
                text(
                    "SELECT signal_id, kind, at, payload "
                    "FROM review.kis_us_daymarket_pilot_events ORDER BY seq"
                ),
            )
        ).all()
    except Exception as exc:
        return _unknown("p6", "USD", f"p6_journal_unreadable:{type(exc).__name__}")

    try:
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for signal_id, kind, _at, raw in rows:
            if kind not in {"kill", "position_report"}:
                groups[signal_id].append((kind, _payload(raw)))

        gross = Decimal(0)
        costs = Decimal(0)
        reasons: list[str] = []
        for signal_id, group in groups.items():
            claim_kind, claim = group[0]
            if claim_kind != "claim":
                continue
            fill = next((p for k, p in group if k == "filled"), None)
            if fill is None:
                if not any(kind in {"rejected", "cancelled"} for kind, _ in group):
                    reasons.append(f"p6_unresolved:{signal_id}")
                continue
            try:
                fill_price = _dec(fill["fill_price"])
                fee_raw = fill.get("broker_fee")
                # Claims written before hk 8217 carry no quantity: one share.
                quantity = claim.get("quantity", 1)
                if type(quantity) is not int or quantity < 1:
                    raise ValueError("p6 claim quantity")
                leg = reserve_leg_cost(
                    side=claim["side"],
                    fill_price=fill_price,
                    broker_fee=_dec(fee_raw) if fee_raw is not None else None,
                    quantity=quantity,
                )
                costs += _dec(fee_raw) if fee_raw is not None else leg.loss_gate_cost
                if claim["side"] == "sell":
                    gross += (fill_price - _dec(claim["entry_price"])) * quantity
            except (KeyError, InvalidOperation, ValueError):
                reasons.append(f"p6_fill_unparsed:{signal_id}")
                continue
        return PilotLedger(
            pilot="p6",
            realized=None if reasons else gross - costs,
            currency="USD",
            unknown_reasons=tuple(reasons),
        )
    except Exception as exc:
        return _unknown("p6", "USD", f"p6_ledger_failed:{type(exc).__name__}")


# ------------------------------------------------------------- P5 (KRW)


async def p5_ledger(session) -> PilotLedger:
    try:
        rows = (
            await _read_rows(
                session,
                text(
                    "SELECT claim_id::text AS claim, kind, details "
                    "FROM review.bithumb_pilot_events "
                    "ORDER BY recorded_at, event_id"
                ),
            )
        ).all()
    except Exception as exc:
        return _unknown("p5", "KRW", f"p5_journal_unreadable:{type(exc).__name__}")

    try:
        claims = {}
        queries = {}
        terminals = {}
        for claim, kind, raw in rows:
            if kind == "claim":
                claims[claim] = _payload(raw)
            elif kind == "terminal":
                terminals[claim] = _payload(raw)
            elif kind == "query":
                queries[claim] = _payload(raw)

        realized = Decimal(0)
        reasons: list[str] = []
        positions: dict[str, tuple[Decimal, Decimal]] = {}
        for claim, details in claims.items():
            market, side = details["market"], details["side"]
            if side not in {"bid", "ask"}:
                raise ValueError("unsupported side")
            evidence = terminals.get(claim)
            if evidence is None:
                # A bound query accounts for the executed portion. The live
                # remainder may have filled since the query.
                reasons.append(f"p5_unresolved:{claim}")
                evidence = queries.get(claim)
            if evidence is None or evidence.get("outcome") in {"not_sent", "rejected"}:
                continue
            qty = _dec(evidence["executed_quantity"])
            funds = _dec(evidence["executed_funds"])
            fee = _dec(evidence["paid_fee"])
            if min(qty, funds, fee) < 0 or bool(qty) != bool(funds):
                raise ValueError("invalid fill evidence")
            realized -= fee
            held, cost = positions.get(market, (Decimal(0), Decimal(0)))
            if side == "bid":
                positions[market] = (held + qty, cost + funds)
            else:
                if not qty:
                    continue
                if not held:
                    realized += funds - _dec(details["basis"]) * qty
                    continue
                if (
                    qty > held
                    or details.get("inventory_total_before") is None
                    or (_dec(details["inventory_total_before"]) != held)
                ):
                    reasons.append(f"p5_sale_attribution_unknown:{claim}")
                    continue
                closed_cost = cost * qty / held
                realized += funds - closed_cost
                positions[market] = (held - qty, cost - closed_cost)

        lots = tuple(
            OpenLot("p5", "bithumb", market, qty, cost / qty, "KRW")
            for market, (qty, cost) in positions.items()
            if qty
        )
        return PilotLedger(
            pilot="p5",
            realized=None if reasons else realized,
            currency="KRW",
            open_lots=tuple(lots),
            unknown_reasons=tuple(reasons),
        )
    except Exception as exc:
        return _unknown("p5", "KRW", f"p5_ledger_failed:{type(exc).__name__}")


# ------------------------------------------------- P4 (USDT treated as USD)


def p4_fingerprint_valid(fingerprint: str) -> bool:
    """The P4 account fingerprint shape the P4 runner's settings require."""
    return re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None


async def p4_ledger(session, *, fingerprint: str | None = None) -> PilotLedger:
    """P4 realized P&L for one account of the P4 journal (hk 7651).

    Account resolution, fail closed: an explicit fingerprint wins but must
    match rows in the journal (``p4_account_mismatch`` otherwise); without one,
    the journal's single distinct fingerprint is used, two or more are
    ``p4_account_ambiguous``. An empty journal is zero realized. A given
    fingerprint that is not 64 lowercase hex is ``p4_account_fingerprint_invalid``
    and never falls through to journal inference.
    """
    if fingerprint is not None and not p4_fingerprint_valid(fingerprint):
        return _unknown("p4", "USD", "p4_account_fingerprint_invalid")
    try:
        if fingerprint is None:
            accounts = (
                await _read_rows(
                    session,
                    text(
                        f"SELECT DISTINCT fingerprint FROM {P4_EVENTS_TABLE} "
                        "ORDER BY fingerprint LIMIT 2"
                    ),
                )
            ).all()
            if not accounts:
                return PilotLedger(pilot="p4", realized=Decimal(0), currency="USD")
            if len(accounts) > 1:
                return _unknown("p4", "USD", "p4_account_ambiguous")
            fingerprint = accounts[0][0]
        rows = (
            await _read_rows(
                session,
                text(
                    "SELECT event_key, details "
                    f"FROM {P4_EVENTS_TABLE} "
                    "WHERE fingerprint = :account ORDER BY created_at, event_key"
                ),
                {"account": fingerprint},
            )
        ).all()
        if not rows:
            any_row = (
                await _read_rows(
                    session,
                    text(f"SELECT 1 FROM {P4_EVENTS_TABLE} LIMIT 1"),
                )
            ).first()
            if any_row is not None:
                return _unknown("p4", "USD", "p4_account_mismatch")
            return PilotLedger(pilot="p4", realized=Decimal(0), currency="USD")
    except Exception as exc:
        return _unknown("p4", "USD", f"p4_journal_unreadable:{type(exc).__name__}")

    try:
        events = {key: _payload(raw) for key, raw in rows}
        claims = sorted(
            (v for k, v in events.items() if k.startswith("claim:")),
            key=lambda c: c.get("time", ""),
        )
        reasons: list[str] = []
        realized = Decimal(0)
        outcome_times = {
            f"outcome:{claim['key']}": datetime.fromisoformat(claim["time"])
            for claim in claims
        }
        through = None
        net_cost = None
        cost_required = False
        fill_times: list[tuple[int, datetime | None]] = []
        now = datetime.now(UTC)
        coverage_index = -1
        for index, (key, payload) in enumerate(events.items()):
            snapshot = None
            if key.startswith("income:"):
                cost_required = True
                snapshot = payload
            elif (
                key.startswith("outcome:")
                and key in outcome_times
                and _dec(payload["qty"]) > 0
            ):
                stamp = payload.get("updateTime")
                updated = (
                    datetime.fromtimestamp(stamp / 1000, UTC)
                    if type(stamp) is int
                    else None
                )
                if (updated or outcome_times[key]) < INCOME_START:
                    continue
                cost_required = True
                fill_times.append((index, updated))
                snapshot = payload.get("income")
            if snapshot is None or snapshot.get("net_cost") is None:
                continue
            try:
                observed = datetime.fromisoformat(snapshot["through"])
                cost = _dec(snapshot["net_cost"])
                if (
                    snapshot["since"] != INCOME_START.isoformat()
                    or not INCOME_START <= observed <= now
                ):
                    continue
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
            if through is None or observed >= through:
                through, net_cost, coverage_index = observed, cost, index
        uncovered = [
            stamp
            for index, stamp in fill_times
            if (
                index > coverage_index
                if stamp is None
                else through is None or stamp > through
            )
        ]
        if cost_required:
            if uncovered or net_cost is None:
                pending = bool(uncovered) and all(
                    stamp is not None and stamp <= now < stamp + timedelta(minutes=30)
                    for stamp in uncovered
                )
                reasons.append(
                    "p4_income_refresh_pending"
                    if pending
                    else "p4_income_coverage_unknown"
                )
            else:
                realized += net_cost
        # symbol → (signed_qty, entry_avg_price)
        positions: dict[str, tuple[Decimal, Decimal]] = {}
        for claim in claims:
            outcome = events.get(f"outcome:{claim['key']}")
            if outcome is None:
                reasons.append(f"p4_unresolved:{claim['key']}")
                continue
            try:
                qty = _dec(outcome["qty"])
            except (KeyError, InvalidOperation):
                reasons.append(f"p4_outcome_qty_unparsed:{claim.get('key')}")
                continue
            if not qty:
                continue
            try:
                avg_price = _dec(outcome["avg_price"])
            except (KeyError, InvalidOperation):
                reasons.append(f"p4_outcome_price_missing:{claim.get('key')}")
                continue
            symbol = claim.get("symbol")
            if not symbol:
                reasons.append(f"p4_claim_symbol_missing:{claim.get('key')}")
                continue
            signed = qty * (1 if claim.get("side") == "BUY" else -1)
            if claim.get("exit"):
                old, entry_avg = positions.get(symbol, (Decimal(0), Decimal(0)))
                if old * signed >= 0 or abs(signed) > abs(old):
                    reasons.append(f"p4_exposure_mismatch:{symbol}")
                    continue
                closed = min(abs(old), abs(signed))
                # long: (exit-entry)*closed ; short: (entry-exit)*closed
                realized += (avg_price - entry_avg) * closed * (1 if old > 0 else -1)
                remaining = old + signed
                if remaining:
                    positions[symbol] = (remaining, entry_avg)
                else:
                    del positions[symbol]
            else:
                if symbol in positions:
                    reasons.append(f"p4_exposure_mismatch:{symbol}")
                    continue
                positions[symbol] = (signed, avg_price)

        lots = tuple(
            OpenLot(
                pilot="p4",
                venue=P4_VENUE,
                symbol=symbol,
                quantity=signed,
                entry_price=avg,
                currency="USD",
            )
            for symbol, (signed, avg) in positions.items()
        )
        return PilotLedger(
            pilot="p4",
            realized=None if reasons else realized,
            currency="USD",
            open_lots=lots,
            unknown_reasons=tuple(reasons),
            income_through=through,
        )
    except Exception as exc:
        return _unknown("p4", "USD", f"p4_ledger_failed:{type(exc).__name__}")


async def p7_ledger(session) -> PilotLedger:
    """Aggregate all P7 accounts from its own verified fill evidence."""
    try:
        result = await _read_rows(
            session,
            text("SELECT * FROM review.binance_spot_pilot_events ORDER BY id"),
        )
        groups: dict[str, list[Any]] = defaultdict(list)
        for row in result.mappings().all():
            fingerprint = row.get("fingerprint")
            if not isinstance(fingerprint, str) or not re.fullmatch(
                r"[a-f0-9]{64}", fingerprint
            ):
                return _unknown("p7", "USDT", "p7_account_identity_unknown")
            groups[fingerprint].append(row)
        with localcontext() as context:
            context.prec = 100
            total = Decimal(0)
            now = datetime.now(UTC)
            for rows in groups.values():
                value = project(rows, now=now).realized_pnl_lifetime_usdt
                if value is None:
                    return _unknown("p7", "USDT", "p7_realized_unknown")
                total += value
        return PilotLedger(pilot="p7", realized=total, currency="USDT")
    except Exception as exc:  # noqa: BLE001 - unreadable evidence is unknown
        return _unknown("p7", "USDT", f"p7_journal_unreadable:{type(exc).__name__}")


_READERS = {"p2": p2_ledger, "p5": p5_ledger, "p6": p6_ledger, "p7": p7_ledger}


async def read_ledgers(
    session,
    *,
    pilots: tuple[str, ...] = ("p2", "p4", "p5", "p6", "p7"),
    p4_fingerprint: str | None = None,
) -> tuple[PilotLedger, ...]:
    """Read every requested pilot journal into a ledger (SELECTs only)."""
    out = []
    for pilot in pilots:
        if pilot == "p4":
            out.append(await p4_ledger(session, fingerprint=p4_fingerprint))
        elif pilot in _READERS:
            out.append(await _READERS[pilot](session))
        else:
            out.append(_unknown(pilot, "KRW", f"unknown_pilot:{pilot}"))
    return tuple(out)

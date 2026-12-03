"""Daily live-versus-demo pair report (hk 7516).

The P4 journal and the demo ledger are read locally; live income comes from an
injected read-only reader. Every missing value is reported as ``null`` with its
own evidence status, never as zero.

A pair with no demo claim is ``skipped`` (with its closed TREND-lane reason,
hk 7643) when the TREND lane owns the symbol, and ``not_mirrored`` otherwise.
When the TREND lane cannot be read, unclaimed pairs stay ``not_mirrored`` and
the report says the lane was unreadable; it never guesses a skip.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from typing import Any

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action
from app.services.brokers.binance.usdm_demo_live_pair.planning import client_order_id
from app.services.brokers.binance.usdm_demo_live_pair.report import (
    LegView,
    aggregate,
    leg_view,
    pair_diff,
)
from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner
from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import (
    TrendLane,
    trend_skip_reason,
)

SCHEMA = "binance-demo-live-pair/v1"

# (action, every P4 action) -> {"fee", "realized_pnl", "funding": str|None, "evidence": str}
LiveReader = Callable[[P4Action, Sequence[P4Action]], Awaitable[dict[str, Any]]]


def _dec(value: object) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _leg_json(view: LegView, *, funding: object, evidence: object) -> dict[str, Any]:
    return {
        "status": view.status,
        "qty": _str(view.qty),
        "avg_price": _str(view.avg_price),
        "slippage_bp": _str(view.slippage_bp),
        "fee": _str(view.fee),
        "realized_pnl": _str(view.realized_pnl),
        "funding": None if funding is None else str(funding),
        "evidence": evidence,
    }


async def build_daily_report(
    runner: PairRunner,
    actions: Sequence[P4Action],
    *,
    day: dt.date,
    live_reader: LiveReader | None,
    trend_lane: TrendLane | None,
) -> dict[str, Any]:
    """Per-pair rows and aggregates for the live actions claimed on ``day`` (UTC).

    ``trend_lane`` is ``None`` when the TREND state could not be read.
    """
    selected = [a for a in actions if a.claim_time[:10] == day.isoformat()]
    pairs: list[dict[str, Any]] = []
    diffs: list[dict[str, Decimal | None]] = []
    counts = {"claimed": 0, "skipped": 0, "not_mirrored": 0}
    for action in selected:
        live_extra: dict[str, Any] = (
            await live_reader(action, actions) if live_reader is not None else {}
        )
        live = leg_view(
            side=action.side,
            status=action.live_status,
            reference=action.reference,
            qty=action.live_qty,
            avg_price=action.live_avg_price,
            fee=_dec(live_extra.get("fee")),
            realized_pnl=_dec(live_extra.get("realized_pnl")),
        )
        demo_row = await runner.row_for(action)
        meta = (demo_row.extra_metadata or {}) if demo_row is not None else {}
        ioc = meta.get("ioc") or {}
        evidence = meta.get("demo_evidence") or {}
        skip_reason = (
            trend_skip_reason(action, trend_lane, actions)
            if demo_row is None and trend_lane is not None
            else None
        )
        if demo_row is not None:
            unclaimed = "unsettled"
            counts["claimed"] += 1
        elif skip_reason is not None:
            unclaimed = "skipped"
            counts["skipped"] += 1
        else:
            unclaimed = "not_mirrored"
            counts["not_mirrored"] += 1
        demo = leg_view(
            side=action.side,
            status=ioc.get("status", unclaimed),
            reference=_dec(meta.get("decision_quote")),
            qty=_dec(ioc.get("executed_qty")),
            avg_price=_dec(ioc.get("avg_price")),
            fee=_dec(evidence.get("fee")),
            realized_pnl=_dec(evidence.get("realized_pnl")),
        )
        diff = pair_diff(live, demo)
        diffs.append(diff)
        pairs.append(
            {
                "claim_key": action.claim_key,
                "signal_id": action.signal_id,
                "symbol": action.symbol,
                "side": action.side,
                "is_exit": action.is_exit,
                "signal_time": action.claim_time,
                "demo_client_order_id": client_order_id(action.claim_key),
                "live": _leg_json(
                    live,
                    funding=live_extra.get("funding"),
                    evidence=live_extra.get("evidence", "not_read"),
                ),
                "demo": _leg_json(
                    demo,
                    funding=(evidence.get("funding") or {}).get("funding"),
                    evidence=evidence.get(
                        "status", "unknown" if demo_row is not None else unclaimed
                    ),
                ),
                "skip_reason": skip_reason,
                "diff": {key: _str(value) for key, value in diff.items()},
            }
        )
    return {
        "schema": SCHEMA,
        "date": day.isoformat(),
        "pairs": pairs,
        "pair_counts": counts,
        "trend_lane": "read" if trend_lane is not None else "unreadable",
        "aggregates": aggregate(diffs),
        "unknown_is_null": True,
    }

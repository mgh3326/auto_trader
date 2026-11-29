"""Study orchestration: one pure function from aggregates and events to the report.

Order of operations (fixed, pre-registered):

1. calendar and measured market closes from the regular-session aggregates;
2. measured symbol-sessions (entry print, exit print, prior close);
3. each event mapped to a gap session, then to a *measured* symbol-session;
4. policies A, B (per provider), C (per provider, matched count) at each theta;
5. tests against cash and between B and C at each cost, Holm over the primary
   family; provider table computed from the same events, reported separately.

No randomness and no I/O here. The CLI supplies inputs and records hashes.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

from .constants import (
    CALENDAR_MIN_SYMBOLS,
    COSTS_ROUND_TRIP_BP,
    MAX_UNMEASURED_SHARE,
    MIN_PRIMARY_TRADES,
    MISSING_BAR_REASON,
    PRIMARY_COST_BP,
    THETA_PRIMARY,
    THETA_SENSITIVITY,
)
from .events import EarningsEvent, dedupe_by_session
from .providers import score_providers
from .sessions import (
    Measured,
    SessionAgg,
    build_calendar,
    build_measured,
    close_instants,
    map_release_to_session,
)
from .stats import (
    Summary,
    counts_per_year,
    gap_held_rate,
    holm_adjust,
    per_year,
    select_event,
    select_matched_price,
    select_price_only,
    summarize,
    trades_from,
    welch_difference,
)


def _map_events(
    events: list[EarningsEvent],
    calendar: list[date],
    close_at: Mapping[date, object],
    measured: Mapping[tuple[str, date], Measured],
) -> list[tuple[EarningsEvent, date | None, str | None]]:
    mapped: list[tuple[EarningsEvent, date | None, str | None]] = []
    for event in events:
        if event.known_at is None:
            mapped.append((event, None, event.reason))
            continue
        session, reason = map_release_to_session(event.known_at, calendar, close_at)  # type: ignore[arg-type]
        if session is None:
            mapped.append((event, None, reason))
        elif (event.symbol, session) not in measured:
            mapped.append((event, None, "session_not_measured"))
        else:
            mapped.append((event, session, None))
    return mapped


def _coverage(
    mapped: list[tuple[EarningsEvent, date | None, str | None]],
    max_unmeasured_share: float,
) -> dict[str, object]:
    """Unmeasured share of the release events that fall in a gap window.

    Denominator: events mapped to a calendar session (measured or not). A
    usable release instant that falls intraday, before the first or after the
    last session, is outside every gap window and is not counted here.
    Numerator: events whose session is not measured because bars are missing
    (reason MISSING_BAR_REASON).
    """
    in_window = [m for m in mapped if m[1] is not None or m[2] == MISSING_BAR_REASON]
    missing = [m for m in mapped if m[2] == MISSING_BAR_REASON]
    denominator, numerator = len(in_window), len(missing)
    share = numerator / denominator if denominator else None
    if denominator == 0:
        status = "no_events_in_gap_windows"
    elif share is not None and share > max_unmeasured_share:
        status = "coverage_failure"
    else:
        status = "ok"
    return {
        "denominator_events_in_gap_windows": denominator,
        "unmeasured_missing_bars": numerator,
        "unmeasured_share": share,
        "max_unmeasured_share": max_unmeasured_share,
        "status": status,
    }


def _summary_block(trades: list, cost_levels: tuple[int, ...]) -> dict[str, object]:
    return {
        str(cost): {
            "summary": summarize(trades, cost).as_dict(),
            "per_year": per_year(trades, cost),
        }
        for cost in cost_levels
    }


def run_study(
    aggs: Mapping[tuple[str, date], SessionAgg],
    benzinga_events: list[EarningsEvent],
    sec_events: list[EarningsEvent],
    *,
    calendar_min_symbols: int = CALENDAR_MIN_SYMBOLS,
    min_primary_trades: int = MIN_PRIMARY_TRADES,
    max_unmeasured_share: float = MAX_UNMEASURED_SHARE,
) -> dict[str, object]:
    calendar = build_calendar(aggs.values(), min_symbols=calendar_min_symbols)
    close_at = close_instants(aggs.values())
    measured = build_measured(aggs, calendar, close_at)
    all_trades = trades_from(measured.values())

    mapped_bz = _map_events(benzinga_events, calendar, close_at, measured)
    mapped_sec = _map_events(sec_events, calendar, close_at, measured)
    keys_bz = dedupe_by_session([(e, s) for e, s, _ in mapped_bz])
    keys_sec = dedupe_by_session([(e, s) for e, s, _ in mapped_sec])
    bz_key_set = set(keys_bz)
    sec_key_set = set(keys_sec)

    by_identity: dict[int, tuple[date | None, str | None]] = {}
    for mapped_event, session, reason in (*mapped_bz, *mapped_sec):
        by_identity[id(mapped_event)] = (session, reason)

    def session_of(event: EarningsEvent) -> tuple[date | None, str | None]:
        return by_identity.get(id(event), (None, "unknown"))

    providers = score_providers(benzinga_events, sec_events, session_of)

    policies: dict[str, dict[str, object]] = {}
    primary_sets: dict[str, list] = {}
    for theta in (THETA_PRIMARY, *THETA_SENSITIVITY):
        label = f"theta_{round(theta * 100):02d}pct"
        a_trades = select_price_only(all_trades, theta)
        b_sec = select_event(all_trades, sec_key_set, theta)
        b_bz = select_event(all_trades, bz_key_set, theta)
        c_sec = select_matched_price(all_trades, counts_per_year(b_sec))
        c_bz = select_matched_price(all_trades, counts_per_year(b_bz))
        sets = {
            "A_price_only": a_trades,
            "B_price_event_sec": b_sec,
            "B_price_event_benzinga": b_bz,
            "C_price_matched_sec_count": c_sec,
            "C_price_matched_benzinga_count": c_bz,
        }
        policies[label] = {
            name: {
                "trades": len(trades),
                "by_cost": _summary_block(trades, COSTS_ROUND_TRIP_BP),
                "gap_held_rate": gap_held_rate(trades),
            }
            for name, trades in sets.items()
        }
        if theta == THETA_PRIMARY:
            primary_sets = sets

    # Pre-registered gate: an alpha claim needs enough primary trades and
    # coverage that does not fail. Otherwise the primary tests are withheld.
    primary_b_sec = len(primary_sets.get("B_price_event_sec", []))
    coverage = {
        "benzinga": _coverage(mapped_bz, max_unmeasured_share),
        "sec": _coverage(mapped_sec, max_unmeasured_share),
    }
    reasons: list[str] = []
    if primary_b_sec < min_primary_trades:
        reasons.append(
            f"insufficient_sample: B_price_event_sec has {primary_b_sec} measured trades "
            f"at theta {THETA_PRIMARY:.0%}, below {min_primary_trades}"
        )
    for provider, cov in coverage.items():
        if cov["status"] != "ok":
            reasons.append(f"coverage: {provider} status {cov['status']}")
    tests_primary = _primary_tests(primary_sets) if not reasons else None

    return {
        "primary_gate": {
            "alpha_claim": "no_claim" if reasons else "tested",
            "reasons": reasons,
            "b_price_event_sec_trades": primary_b_sec,
            "min_primary_trades": min_primary_trades,
            "coverage": coverage,
        },
        "calendar": {
            "sessions": len(calendar),
            "first": calendar[0].isoformat() if calendar else None,
            "last": calendar[-1].isoformat() if calendar else None,
        },
        "measured_symbol_sessions": len(measured),
        "events": {
            "benzinga_mapped_sessions": len(keys_bz),
            "sec_mapped_sessions": len(keys_sec),
        },
        "providers": providers,
        "policies": policies,
        "tests_primary_theta": tests_primary,
        "primary_cost_bp": PRIMARY_COST_BP,
    }


def _primary_tests(sets: Mapping[str, list]) -> dict[str, object]:
    """Tests against cash and paired B-vs-C differences at every cost level."""
    pvalues: dict[str, float | None] = {}
    rows: dict[str, dict[str, object]] = {}
    for cost in COSTS_ROUND_TRIP_BP:
        for name in (
            "A_price_only",
            "B_price_event_sec",
            "B_price_event_benzinga",
            "C_price_matched_sec_count",
            "C_price_matched_benzinga_count",
        ):
            summary: Summary = summarize(sets[name], cost)
            key = f"{name}@{cost}bp_vs_cash"
            pvalues[key] = summary.p_mean_gt_zero
            rows[key] = {
                "policy": name,
                "cost_bp": cost,
                "mean_net": summary.mean_net,
                "p_one_sided": summary.p_mean_gt_zero,
                "n": summary.n,
            }
        for b_name, c_name in (
            ("B_price_event_sec", "C_price_matched_sec_count"),
            ("B_price_event_benzinga", "C_price_matched_benzinga_count"),
        ):
            diff = welch_difference(sets[b_name], sets[c_name], cost)
            key = f"{b_name}_minus_{c_name}@{cost}bp"
            pvalues[key] = diff["p_two_sided"]  # type: ignore[assignment]
            rows[key] = {"pair": [b_name, c_name], "cost_bp": cost, **diff}
    adjusted = holm_adjust(pvalues)
    for key, adj in adjusted.items():
        rows[key]["p_holm"] = adj
    return {"family_size": len(pvalues), "rows": rows}

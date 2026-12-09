"""Versioned definitions of the three KR confirmed signals (hk 8600).

Every threshold and the RS blend live here, once, as data. A definition's
identity is ``(name, version)``; its content hash is stored with it, so a value
that changes without a new version is caught (the store refuses the drift and a
test pins the hashes). A definition change therefore always means a new version
and old results stay readable under the version that produced them.

All v1 values are **inferred**, not specified: Quantus (https://www.quantus.kr/signal)
does not publish its formulas. They were fixed from the KR rows of the public
``board_hot``/``board_all`` extraction (``finance-ref-analysis``,
``extracted/quantus-2026-12-07/``) *before* the comparison in
``docs/research/8600-kr-signals-vs-quantus.md`` was run. The ``inference`` text
of each definition records what was observed and how closely the value fits.
Nothing here is an order, ranking weight or policy input.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

#: Signals, in the order they are reported.
HIGH52 = "high52"
VOL = "vol"
RS = "rs"
SIGNALS: tuple[str, ...] = (HIGH52, VOL, RS)

#: Stages per signal. ``undeterminable`` is never a stage: it is a closed reason.
STAGES: dict[str, tuple[str, ...]] = {
    HIGH52: ("near", "breakout"),
    VOL: ("surge", "breakout"),
    RS: ("leader",),
}

#: Closed reasons a symbol cannot be judged for a signal. A symbol that cannot
#: be judged is never reported as "no signal".
UNDETERMINABLE_REASONS: tuple[str, ...] = (
    "insufficient_history",
    "missing_session_bar",
    "unsettled_bar",
    "invalid_bar",
    "halted_suspect",
    "trading_suspended",
    "delisted",
    "no_volume",
)

VERSION_V1 = "v1"

#: Share of the (non-suspended, non-delisted) active universe that must have a
#: settled bar for the signal session before a run may be recorded. Below it the
#: collection is considered incomplete: an RS percentile over a partial universe
#: would be wrong and first-capture times are never rewritten. Not part of any
#: signal's definition.
MIN_SESSION_COVERAGE = Decimal("0.95")


@dataclass(frozen=True)
class Definition:
    name: str
    version: str
    params: dict[str, Any]
    inference: dict[str, Any]
    basis: str = "inferred"

    @property
    def params_sha256(self) -> str:
        return params_sha256(self.params)


def params_sha256(params: dict[str, Any]) -> str:
    """Content hash of a params object (canonical JSON, sorted keys)."""
    canonical = json.dumps(params, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- v1 parameter values -----------------------------------------------------
# Decimals are kept as strings in ``params`` so the stored JSON is exact.
HIGH52_PARAMS_V1: dict[str, Any] = {
    # Highest intraday high over this many sessions, including the signal session.
    "window_sessions": 252,
    # pct = close / window_high - 1 (<= 0). near: pct >= -near_pct.
    "near_pct": "0.05",
    # breakout: the window high was set within the last breakout_max_days
    # sessions (days_since_high <= breakout_max_days) and pct >= -breakout_pct.
    "breakout_pct": "0.03",
    "breakout_max_days": 3,
}
VOL_PARAMS_V1: dict[str, Any] = {
    # ratio = volume(signal session) / mean(volume of the prior baseline_sessions).
    "baseline_sessions": 20,
    "surge_ratio": "1.8",
    # breakout = surge and close >= near_high_fraction * max(high of the prior
    # near_high_sessions sessions, excluding the signal session).
    "near_high_sessions": 20,
    "near_high_fraction": "0.98",
}
RS_PARAMS_V1: dict[str, Any] = {
    # blend = sum(weight_i * (close[t] / close[t - horizon_i] - 1)), sessions.
    "horizons": [63, 126, 189, 252],
    "weights": ["0.4", "0.2", "0.2", "0.2"],
    # percentile = mid-rank of the blend among judged symbols, 1..99.
    # leader: percentile >= leader_percentile.
    "leader_percentile": 90,
}

DEFINITIONS_V1: dict[str, Definition] = {
    HIGH52: Definition(
        name=HIGH52,
        version=VERSION_V1,
        params=HIGH52_PARAMS_V1,
        inference={
            "source": "Quantus board_hot KR KOSPI/KOSDAQ rows, close 2026-12-07 (405 rows)",
            "observed": (
                "pct == close / max(high, last 252 sessions incl. signal day) - 1 "
                "(98% of rows within rounding); near rows have pct >= -0.05; "
                "breakout rows have pct >= -0.0231 (KR) / -0.0299 (US) with "
                "days <= 3, while near rows with days <= 3 all have pct < -0.0305; "
                "no near row with pct >= -0.03 has days < 4"
            ),
            "inferred": "near_pct 0.05, breakout_pct 0.03, breakout_max_days 3",
            "not_specified_by_quantus": "all values",
        },
    ),
    VOL: Definition(
        name=VOL,
        version=VERSION_V1,
        params=VOL_PARAMS_V1,
        inference={
            "source": "Quantus board_hot KR KOSPI/KOSDAQ rows, close 2026-12-07",
            "observed": (
                "no surge/breakout row has ratio < 1.8 and no 'none' row has "
                "ratio >= 1.8; vol breakout rows all have near_high=true; "
                "near_high matches close >= 0.98 * max(high, prior 20 sessions) "
                "on 391 of 391 rows; ratio vs volume / mean(prior 20 sessions) "
                "matches within 1% on about 38% of rows (Quantus volume basis "
                "differs for the rest)"
            ),
            "inferred": "surge_ratio 1.8, baseline 20 sessions, near_high 98% of 20-session high",
            "not_specified_by_quantus": "all values",
        },
    ),
    RS: Definition(
        name=RS,
        version=VERSION_V1,
        params=RS_PARAMS_V1,
        inference={
            "source": "Quantus board_hot KR KOSPI/KOSDAQ rows, close 2026-12-07 (398 rows with rs)",
            "observed": (
                "rs is an integer 1..99 percentile within the KR universe; the "
                "63/126/189/252-session blend with weights 0.4/0.2/0.2/0.2 gives "
                "Spearman 0.976 against Quantus rs on those rows (the best of the "
                "blends tried; an unconstrained regression of rs on horizon "
                "percentiles puts its weight on the 60/180/250-session returns); "
                "meta_fresh filter_counts.rs for KR stocks (309 of 2,524) is the "
                "size of a rs >= 90 cut. board_hot holds only rows with some "
                "signal, so these rows are a selected sample: the blend and the "
                "cut are an approximation, not an exact match (our percentile "
                "runs about 1.5-2.5 points above Quantus's on the rows seen)"
            ),
            "inferred": "IBD-style blend, leader at percentile >= 90",
            "not_specified_by_quantus": "all values",
        },
    ),
}


def definition_versions() -> dict[str, str]:
    """The version of each signal that a run made by this code uses."""
    return {name: d.version for name, d in DEFINITIONS_V1.items()}


def decimal_param(params: dict[str, Any], key: str) -> Decimal:
    return Decimal(str(params[key]))

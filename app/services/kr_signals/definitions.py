"""Versioned definitions of the three KR confirmed signals (hk 8600).

Every threshold and the RS blend live here, once, as data. A definition's
identity is ``(name, version)``; its content hash is stored with it, so a value
that changes without a new version is caught (the store refuses the drift and a
test pins the hashes). A definition change therefore always means a new version
and old results stay readable under the version that produced them.

v1 uses the Quantus published screen criteria (퀀터스 공개 정의 기반).
The source and our KRX implementation choices are persisted with the definition.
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
    "official_close_conflict",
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
    "window_sessions": 252,
    "minimum_sessions": 200,
    "near_pct": "0.05",
    "breakout_pct": "0.03",
    "breakout_recent_sessions": 3,
}
VOL_PARAMS_V1: dict[str, Any] = {
    "baseline_sessions": 20,
    "surge_ratio": "1.8",
    "near_high_sessions": 20,
    "near_high_fraction": "0.98",
    "require_new_high": True,
}
RS_PARAMS_V1: dict[str, Any] = {
    "horizon_months": [3, 6, 9, 12],
    "weights": ["2", "1", "1", "1"],
    "leader_percentile": 90,
}

QUANTUS_BASIS_LABEL = "퀀터스 공개 정의 기반"
_QUANTUS_SOURCE = "https://www.quantus.kr/signal (public screen bundle)"

DEFINITIONS_V1: dict[str, Definition] = {
    HIGH52: Definition(
        name=HIGH52,
        version=VERSION_V1,
        params=HIGH52_PARAMS_V1,
        basis="specified",
        inference={
            "source": _QUANTUS_SOURCE,
            "label": QUANTUS_BASIS_LABEL,
            "implementation": (
                "252 KRX sessions; use available history from 200 sessions; "
                "strict new highs; last 3 includes today"
            ),
        },
    ),
    VOL: Definition(
        name=VOL,
        version=VERSION_V1,
        params=VOL_PARAMS_V1,
        basis="specified",
        inference={
            "source": _QUANTUS_SOURCE,
            "label": QUANTUS_BASIS_LABEL,
            "implementation": "Average and previous high use the prior 20 KRX sessions",
        },
    ),
    RS: Definition(
        name=RS,
        version=VERSION_V1,
        params=RS_PARAMS_V1,
        basis="specified",
        inference={
            "source": _QUANTUS_SOURCE,
            "label": QUANTUS_BASIS_LABEL,
            "implementation": (
                "Calendar month offsets, previous-or-equal KRX session, "
                "mid-rank percentile across eligible KR stocks"
            ),
        },
    ),
}


def definition_versions() -> dict[str, str]:
    """The version of each signal that a run made by this code uses."""
    return {name: d.version for name, d in DEFINITIONS_V1.items()}


def decimal_param(params: dict[str, Any], key: str) -> Decimal:
    return Decimal(str(params[key]))

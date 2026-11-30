"""Locked constants and the default-off gate for the demo live-pair shadow."""

from __future__ import annotations

import os
from decimal import Decimal

GATE_ENV = "BINANCE_DEMO_LIVE_PAIR_ENABLED"
PAIR_TAG = "hk7516-demo-live-pair"
PRODUCT = "usdm_futures"
DEMO_HOST = "demo-fapi.binance.com"
P4_FINGERPRINT_ENV = "BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT"

# Same universe and IOC bound as the P4 pilot (scripts/binance_usdm_live_pilot.py).
UNIVERSE = frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"})
PRICE_BOUND = Decimal("0.002")
# P4 FILL_HALT: a single demo leg above this notional is refused.
LEG_NOTIONAL_CAP = Decimal("63")
# P4 MAX_POSITIONS: the demo shadow never holds more roots than the live pilot.
ROOT_CAP = 4
MAX_BOOK_AGE_MS = 5_000
# Terminal Binance order statuses that prove the live action reached the venue.
TERMINAL_STATUSES = frozenset(
    {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
)


class PairLimitsChanged(RuntimeError):
    """A locked constant drifted from its reviewed value."""


def assert_locked() -> None:
    if (
        LEG_NOTIONAL_CAP != Decimal("63")
        or PRICE_BOUND != Decimal("0.002")
        or ROOT_CAP != 4
        or UNIVERSE != {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"}
    ):
        raise PairLimitsChanged("demo live-pair limits changed")


def pair_enabled(environ: os._Environ | dict[str, str] | None = None) -> bool:
    """Exact-string gate; anything other than ``"true"`` keeps the shadow off."""
    source = os.environ if environ is None else environ
    return source.get(GATE_ENV) == "true"

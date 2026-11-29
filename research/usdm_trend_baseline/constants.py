"""Fixed research constants for the USD-M baseline (hk 7301, manifest HK-7301).

These are the pre-registered inputs. Nothing here is searched, tuned or read
from the environment. The TREND-TSMOM values mirror
``app/services/brokers/binance/trend/constants.py`` as a specification only;
this package never imports broker code.
"""

from __future__ import annotations

from datetime import date

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")

# Common archive window. SOLUSDT USD-M history starts in Sep 2020, so the
# common window starts on 2020-10-01. The end is exclusive: 2025+ is the sealed
# corpus and the engine refuses any window that reaches past it.
# Pre-registered full window (manifest v1). It fails the fail-closed loader on
# archive gaps and is recorded as unverified; see manifest v2.
WINDOW_START: date = date(2020, 10, 1)
WINDOW_END_EXCLUSIVE: date = date(2025, 1, 1)
ARCHIVE_LAST_MONTH: str = "2024-12"
# Verified complete-data window (manifest v2): the longest UTC span on which all
# four symbols have complete trade klines, mark klines and funding.
VERIFIED_WINDOW_START: date = date(2023, 2, 25)

# Decisions wait for the longest signal warm-up (EWMAC slow span 64 needs about
# 4x its span; 256 days is the pre-registered value).
WARMUP_DAYS: int = 256

HOUR_MS: int = 3_600_000
DAY_MS: int = 86_400_000

# Costs (pre-registered). Taker fee per side on traded notional, and slippage
# per side on trade price. Both are kept as separate series in the output.
TAKER_FEE: float = 0.0005
SLIPPAGE_BPS: float = 2.0

# Risk budget: each symbol's allocation is W of equity; exposures are capped at
# 2W for the EWMAC variants. TREND-TSMOM's leg cap is a fraction W = 60/240 of
# its gross budget, so the same W is the comparable allocation.
W: float = 0.25
EXPOSURE_CAP_MULTIPLE: float = 2.0

# Carver EWMAC (fixed pre-registered spans; no search).
EWMAC_FAST_SPAN: int = 16
EWMAC_SLOW_SPAN: int = 64
FORECAST_TARGET_ABS: float = 10.0
FORECAST_CAP: float = 20.0
VOL_SPAN_EWMAC: int = 36

# TREND-TSMOM-v1 seal inputs, as re-expressed on daily closes.
SIGMA_STAR: float = 0.60
TREND_VOL_SPAN: int = 20
TREND_LOOKBACK_DAYS: int = 60
HARD_STOP_FRACTION: float = 0.10
TIME_EXIT_DAYS: int = 30
TREND_TICK_HOURS: int = 4
MAX_CONCURRENT_POSITIONS: int = 4
KILL_SWITCH_CONSECUTIVE_STOPS: int = 2

ANNUALISATION_DAYS: int = 365

# Funding settles every 8h normally; a larger gap in the settlement series means
# missing archive data and the run stops as unverified.
FUNDING_MAX_GAP_HOURS: int = 8
# Archive funding timestamps carry up to ~47 ms of jitter; a calc_time this close
# to a whole hour is snapped to it, anything further is a data error.
FUNDING_SNAP_TOLERANCE_MS: int = 1_000

VARIANTS: tuple[str, ...] = ("v1-ewmac-fixed", "v2-ewmac-voltarget", "v3-trend-l60")

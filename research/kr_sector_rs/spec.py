"""Frozen choices for hk 7322. Changes require a new manifest version."""

from datetime import date
from decimal import Decimal

SPEC_ID = "kr-sector-rs-v1"
HYPOTHESIS_ID = "HK-7322-kr-sector-rs"
MANIFEST_PATH = "research/experiments/manifests/hk-7322-kr-sector-rs.json"
REGISTRY_PATH = "research/experiments/registry.json"

DESIGN_START = date(2024, 1, 2)
DESIGN_END = date(2024, 12, 31)
SEALED_AFTER = date(2025, 1, 1)

HORIZONS = (("1w", 5), ("1m", 21), ("3m", 63), ("6m", 126))
SMA_DAYS = 50
MIN_SECTOR_MEMBERS = 3
TOP_N = 20
OPENING_BARS = 15
BREAKOUT_BARS = 5
ROUND_TRIP_COST = Decimal("0.004")
TOP_THIRD_DENOMINATOR = 3

ENTRY_MINUTE = (9, 15)
EXIT_MINUTE = (15, 19)
ARM_A = "A_price_only"
ARM_B = "B_sector_top_third"
ARM_C = "C_price_only_matched"
ARMS = (ARM_A, ARM_B, ARM_C)
LEGS = ("breakout", "pullback")

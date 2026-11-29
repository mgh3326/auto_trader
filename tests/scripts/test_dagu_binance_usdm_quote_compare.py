"""Static persistence contract for the unregistered Binance USD-M Dagu copy."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = (
    Path(__file__).resolve().parents[2]
    / "deploy/dagu/at-binance-usdm-quote-compare"
)
RECORD_DIR = "/root/at-run/records/binance_usdm_quote_compare"


def test_dagu_records_survive_disposable_container_exit() -> None:
    doc = yaml.safe_load((ROOT / "at-binance-usdm-quote-compare.yaml").read_text())
    (step,) = doc["steps"]
    command = step["command"]

    assert f"mkdir -p {RECORD_DIR} && docker run" in command
    assert (
        f"--mount type=bind,source={RECORD_DIR},target={RECORD_DIR}" in command
    )
    assert f"--record-dir {RECORD_DIR}" in command

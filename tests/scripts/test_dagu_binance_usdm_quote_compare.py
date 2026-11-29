"""Static persistence contract for the unregistered Binance USD-M Dagu copy."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2] / "deploy/dagu/at-binance-usdm-quote-compare"
HOST_RECORD_DIR = "/root/at-run/records/binance_usdm_quote_compare"
CONTAINER_RECORD_DIR = "/app/tmp"


def _command() -> str:
    doc = yaml.safe_load((ROOT / "at-binance-usdm-quote-compare.yaml").read_text())
    (step,) = doc["steps"]
    return step["command"]


def test_dagu_records_survive_disposable_container_exit() -> None:
    command = _command()

    assert (
        f"install -d -o 10001 -g 10001 -m 0700 {HOST_RECORD_DIR} && docker run"
        in command
    )
    assert (
        f"--mount type=bind,source={HOST_RECORD_DIR},target={CONTAINER_RECORD_DIR}"
        in command
    )
    assert f"--record-dir {CONTAINER_RECORD_DIR}" in command


def test_dagu_invokes_collector_as_module() -> None:
    command = _command()

    assert (
        "/app/.venv/bin/python -m scripts.binance_usdm_quote_compare --once" in command
    )
